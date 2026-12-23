"""P1.1 and P1.2: the server-owned founder journey (IF-P1-03).

One poll replaces the dashboard's parallel reads. For a new-journey startup it
says which of 7 stages the founder is at, which of the 3 states that is
(Working on it, Your turn, Done), and the single next button: an ask when it
is the founder's turn (only the 8 asks of contract section 3), otherwise one
next step. Copy is the exact founder copy of contract section 11.2, rendered
verbatim by the client.

The legacy cohort short-circuits before any expensive read, so La Vie,
TalaThrive, Vyavos, PawShare, mlai.au and every other legacy organisation get
``stage: "legacy"`` and the client keeps today's pages.

The body never carries a failure-registry key (no ``code``-style keys): a
registry action is mapped to an ask here, and a run's fingerprint is exposed
only as the opaque ``supportCode``.
"""
from __future__ import annotations

import hashlib
import importlib
import logging
import math
from datetime import timedelta

from django.conf import settings
from django.core.cache import cache
from django.utils import timezone
from django.utils.dateparse import parse_datetime

from . import founder_journey_cohort as cohorts

logger = logging.getLogger(__name__)

VERSION = 1

# The asks (contract section 3). Nothing else is ever sent as action.id.
# ``choose_articles_page`` is sent only when the founder's recorded consent
# says they choose the page (plan A9, decision D3); otherwise MLAI picks it.
# ``deploy_site`` is sent only while the deploy link is on (plan C14,
# ``ARTICLES_LIVE_URL_VERIFICATION_ENABLED``), worded for the founder's host.
# ``waiting_github_owner_approval`` and its fallback ``choose_repository`` are
# the founder's GitHub organisation-owner request (plan E13).
# ``send_pr_to_reviewer`` replaces ``approve_on_github`` when the founder
# cannot merge alone: a required review or read-only access (plan E8).
FOUNDER_ASKS = ("review_draft", "describe_customer", "agree_terms", "authorize_github", "approve_setup",
                "approve_on_github", "buy_points", "approve_join_request", "choose_articles_page", "deploy_site",
                "waiting_github_owner_approval", "choose_repository", "send_pr_to_reviewer", "confirm_profile")
# Asks sent only to clients that opt in with ?onboarding=3 (startup_onboarding).
ONBOARDING_ASKS = frozenset({"confirm_profile"})
NEXT_KINDS = ("add_website", "write_first_article", "write_article", "view_progress", "view_draft", "view_article")
STAGES = ("website", "first_article", "writing", "review", "setup", "publishing", "done")
HOLDING_REASONS = ("slow", "website_update", "busy_today")

# Failure-registry action ids mapped to founder asks (contract section 3).
REGISTRY_ASKS = {
    "review_setup": "approve_setup",
    "merge_pr": "approve_on_github",
    "review_github_permissions": "authorize_github",
    "review_github_app_permissions": "authorize_github",
    "authorize_github": "authorize_github",
    "review_draft": "review_draft",
    "buy_points": "buy_points",
}
# Registry actions the new journey no longer asks the founder for. They show
# Working on it (slow) and log one founder_journey_retired_action line.
RETIRED_ACTIONS = frozenset({"choose_articles_page", "configure_website", "deploy_site", "remove_setup_example",
                             "provide_credentials"})
# Retired unless the founder's recorded consent says they choose the page
# (``page_policy == "pick"``): then Home shows the ask (plan A9, D3).
PAGE_CHOICE_ACTION = "choose_articles_page"
# Un-retired while the deploy link is on (plan C14): merging that does not
# reach the live site is one named ask, worded for the host class.
DEPLOY_ACTION = "deploy_site"
# Plan E8: a protected branch or a founder without merge rights gets a share
# link for their reviewer, never a stuck "approve it on GitHub".
REVIEWER_ACTION = "send_pr_to_reviewer"


def retired_actions(*, page_policy=None) -> frozenset:
    """The retired owner actions for an operation whose consent records ``page_policy``."""
    from .website_deploy_link import enabled as deploy_link_enabled
    retired = RETIRED_ACTIONS - {PAGE_CHOICE_ACTION} if page_policy == "pick" else RETIRED_ACTIONS
    return retired - {DEPLOY_ACTION} if deploy_link_enabled() else retired


SETUP_ASKS = frozenset({"approve_setup", "authorize_github", "approve_on_github"})
# Plan E13: a pending GitHub organisation-owner request, and its picker fallback.
OWNER_WAIT_ACTION = "waiting_github_owner_approval"
REPOSITORY_PICKER_ACTION = "choose_repository"
OWNER_REQUEST_ASKS = frozenset({OWNER_WAIT_ACTION, REPOSITORY_PICKER_ACTION})

POLL_AFTER_MS = {"working": 5000, "publishing": 15000, "your_turn": 30000, None: 30000, "done": 60000,
                 "legacy": 60000}
SLOW_AFTER_CAP_SECONDS = 1800
GITHUB_RETURN_WINDOW = timedelta(minutes=15)
WEBSITE_CACHE_SECONDS = 15
WEBSITE_CACHE_PREFIX = "founder-journey:website:"
LATEST_RUN_SCAN = 20

ACTIVE_STATUSES = frozenset({"queued", "running", "processing", "pending", "starting", "in_progress",
                             "awaiting_delivery_mode", "awaiting_confirmation"})
FAILED_STATUSES = frozenset({"failed", "blocked", "denied"})
DELIVERED_STATUSES = frozenset({"completed", "awaiting_approval", "approval_required"})
SETUP_WORKFLOWS = ("article_system_setup",)
SETUP_PREVIEW_READY_STATUSES = frozenset({"awaiting_approval", "approval_required"})
SETUP_STOPPED_STATUSES = frozenset({"failed", "cancelled", "denied"})
HIDDEN_CANCELLATIONS = frozenset({"superseded", "article_discarded", "draft_deleted"})
OWNER_CANCELLATIONS = frozenset({"owner_cancelled", "draft_deleted", "article_discarded"})

# Founder copy, contract section 11.2 (exact strings; no em or en dashes).
EMAIL_CLAUSE = "We'll email you when it's ready."
COPY = {
    "website": ("What's your startup's website?", "We'll read it and fill in the rest.", "Add your website"),
    "connect_github": ("Connect your website on GitHub",
                       "Your first article is on us once your website and articles page are connected.",
                       "Continue setup"),
    "first_free_topic": ("Your first article is on us", "Here's your first article: {topic}", "Write my first article · free"),
    "first_free": ("Your first article is on us", "Pick a topic and we'll write it.", "Write my first article · free"),
    "first_paid": ("Your articles", "Pick a topic and we'll write it.", "Write an article · {price} points"),
    "daily_cap": ("Your first article is on us", "Free first articles are busy today. Please try again tomorrow.", None),
    "failed_free": ("Your first article is on us",
                    "We couldn't write this one. Your free article is still waiting for you.",
                    "Write my first article · free"),
    "failed_refunded": ("Your articles", "We couldn't write this one. Your points are back.",
                        "Write an article · {price} points"),
    "failed_refund_pending": ("Your articles", "We couldn't write this one. We're returning your points.",
                              "Write an article · {price} points"),
    "failed": ("Your articles", "We couldn't write this one.", "Write an article · {price} points"),
    # B10: a generic stop (no, generic or unregistered code) is ours to fix.
    "fixing_free": ("We're fixing this", "Your free article is still waiting for you.", "Write my first article · free"),
    "fixing_refunded": ("We're fixing this", "Your points are back.", "Write an article · {price} points"),
    "fixing_refund_pending": ("We're fixing this", "We're returning your points.", "Write an article · {price} points"),
    "fixing": ("We're fixing this", "Our team needs to check this.", "Write an article · {price} points"),
    "describe_customer": ("Who is your typical customer?", "We'll write your first article for them.",
                          "Describe your customer"),
    "buy_points": ("This article uses {price} points. You have {balance}.", None, "Get {shortfall} more points"),
    "agree_terms": ("Our terms were just updated", "Please tick to agree again.", "Review the terms"),
    "confirm_profile": ("Confirm your startup's name and what you do",
                        "We've filled in what we could from your website. It takes about a minute.", "Check details"),
    "writing_queued": ("Working on it", "You're {ordinal} in line · about {minutes} minutes.", "See progress"),
    "writing_queued_no_eta": ("Working on it", "You're {ordinal} in line.", "See progress"),
    "writing_running": ("Working on it", "Usually about {minutes} minutes.", "See progress"),
    "writing_running_no_eta": ("Working on it", "Writing your article.", "See progress"),
    "writing_slow": ("Working on it", "Taking a little longer than usual.", "See progress"),
    "writing_retrying": ("Working on it", "Taking a little longer than usual.", "See progress"),
    # An article that gets a page of its own. {doing} is the line its progress page is at.
    "article_waiting": ("Your article is on its way", "You're {ordinal} in line.", "See progress"),
    "article_starting": ("Your article is on its way", "We're about to start.", "See progress"),
    "article_writing": ("We're writing your article", "{doing}.", "See progress"),
    "article_writing_slow": ("We're writing your article", "{doing}. This one takes a little longer than usual.", "See progress"),
    "review": ("Your draft is ready", "Tap anything to suggest a change, then copy it to your website.",
               "Review your draft"),
    "approve_setup": ("Your blog page is ready", "Take a look, then add it to your website.", "Take a look"),
    "choose_articles_page": ("Choose your articles page",
                             "We found more than one page on your website that could hold your articles. Pick the one to use.",
                             "Choose a page"),
    "authorize_github": ("We need permission to read your website on GitHub", None, "Give access on GitHub"),
    "approve_on_github": ("Your change is waiting on GitHub", "Approve it on GitHub when you're ready.",
                          "Open on GitHub"),
    "publishing": ("Publishing…", "Waiting for your website to update.", None),
    "done_live": ("Your article is live!", None, "View article"),
    # Published from its own page, which has the button for whatever there is to do.
    "publishing_article": ("Publishing…", "We'll tell you when it's live.", "Open your article"),
    "publishing_stopped": ("Your article isn't online yet", None, "Open your article"),
    "done_files": ("Your article files are on GitHub",
                   "Connect the files to your blog to make the article live.", "Review your draft"),
    # Plan C14 fallback; the ask itself carries the host class's copy.
    "deploy_site": ("Your live site hasn't updated yet",
                    "Your change is merged on GitHub, but your website hasn't picked it up.", "How to fix this"),
    # Plan E8 fallback; the ask itself carries the reviewer's name when known.
    "send_pr_to_reviewer": ("Send this change to your reviewer",
                            "Your website's GitHub settings need someone with review rights to approve this pull "
                            "request before it goes live. Open it and send them the link. If you can review it "
                            "yourself, approve it on GitHub.", "Open the pull request"),
    "done_copy_ready": ("Your article is ready to post", None, "Open your article"),
    # Plan E13: the founder asked their GitHub organisation owner to approve MLAI.
    "waiting_github_owner_approval": ("Waiting for your GitHub owner to approve MLAI",
                                      "Send your GitHub organisation owner this link to approve MLAI, "
                                      "or invite your developer to your team to do it.",
                                      "Copy the link for your owner"),
    "choose_repository_ambiguous": ("Where is your website's code on GitHub?",
                                    "Your GitHub owner approved MLAI. Choose the repository that holds your website.",
                                    "Choose your repository"),
    "choose_repository_expired": ("Where is your website's code on GitHub?",
                                  "Your request to your GitHub owner has expired. "
                                  "Choose your website's repository, or connect GitHub again.",
                                  "Choose your repository"),
    # Shared fallback for an unknown or retired action (contract section 11.1).
    "still_working": ("Working on it", "Still working.", "See progress"),
}
# Bodies that carry the email clause when the draft-ready outbox can email.
EMAIL_CLAUSE_CASES = frozenset({"writing_queued", "writing_queued_no_eta", "writing_running",
                                "writing_running_no_eta", "writing_slow", "article_waiting", "article_starting",
                                "article_writing", "article_writing_slow"})


def api_enabled() -> bool:
    """True when ``MY_STARTUP_FOUNDER_JOURNEY_API_ENABLED`` is on (code default off)."""
    return bool(getattr(settings, "MY_STARTUP_FOUNDER_JOURNEY_API_ENABLED", False))


def _mapping(value):
    return value if isinstance(value, dict) else {}


def ordinal(number: int) -> str:
    """1st, 2nd, 3rd, 4th, ... 11th, 12th, 13th, 21st."""
    number = int(number)
    if 10 <= number % 100 <= 20:
        suffix = "th"
    else:
        suffix = {1: "st", 2: "nd", 3: "rd"}.get(number % 10, "th")
    return f"{number}{suffix}"


def minutes(seconds) -> int:
    """Whole minutes, rounded up, at least 1."""
    return max(1, math.ceil(max(0, float(seconds or 0)) / 60))


def founder_ask(registry_action_id) -> str | None:
    """The founder ask for a registry action id (contract section 3), else None."""
    return REGISTRY_ASKS.get(str(registry_action_id or "").strip())


def etag_for(payload: dict) -> str:
    """First 32 hex chars of sha256 over the canonical bytes of the payload without its etag."""
    from .website_failure_contract import canonical_bytes
    body = {key: value for key, value in payload.items() if key != "etag"}
    return hashlib.sha256(canonical_bytes(body)).hexdigest()[:32]


def matches_if_none_match(header, etag: str) -> bool:
    """Whether an ``If-None-Match`` header names this ETag (quoted, ``W/`` tolerated, lists and ``*``)."""
    if not header or not etag:
        return False
    for item in str(header).split(","):
        value = item.strip()
        if value == "*":
            return True
        if value[:2] in {"W/", "w/"}:
            value = value[2:]
        if value.strip().strip('"') == etag:
            return True
    return False


def _with_etag(payload: dict) -> dict:
    payload["etag"] = etag_for(payload)
    return payload


def legacy_payload(company_id, setup=None) -> dict:
    """The legacy short-circuit body (no reads beyond the cohort and, when asked for, the setup facts).

    ``setup`` is the E6 server-owned setup state (decision D15: every cohort
    gets it). It is added only when the client asked for it, so a client
    that never asks reads exactly the body it always did.
    """
    payload = {
        "version": VERSION, "companyId": str(company_id), "cohort": cohorts.LEGACY, "stage": "legacy",
        "state": None, "headline": None, "body": None, "holdingReason": None, "action": None, "next": None,
        "runId": None, "etaSeconds": None, "queuePosition": None, "draftReadyNotifications": False,
        "switchTopicAvailable": False, "githubReturn": None, "website": None, "firstArticle": None,
        "pollAfterMs": POLL_AFTER_MS["legacy"], "supportCode": None,
    }
    if setup is not None:
        payload["setup"] = setup
    return _with_etag(payload)


# ---------------------------------------------------------------------------
# Lazy sibling modules (be-draft and be-github-b are not in this base).


def _optional_module(name):
    try:
        return importlib.import_module(name)
    except ImportError:
        return None


def draft_ready_notifications(organization, user) -> bool:
    """IF-P1-11 ``can_notify`` through a lazy import; a missing module or an error means False."""
    module = _optional_module("content_factory.founder_notification_outbox")
    can_notify = getattr(module, "can_notify", None)
    if can_notify is None:
        return False
    try:
        return bool(can_notify(organization, user))
    except Exception:
        logger.warning("founder_journey_can_notify_failed org=%s", getattr(organization, "pk", None), exc_info=True)
        return False


def _owner_click_module():
    return _optional_module("content_factory.website_setup_owner_approval")


def _requires_owner_click(organization) -> bool:
    module = _owner_click_module()
    check = getattr(module, "requires_owner_click", None)
    if check is None:
        return False
    try:
        return bool(check(organization))
    except Exception:
        logger.warning("founder_journey_owner_click_check_failed org=%s", getattr(organization, "pk", None),
                       exc_info=True)
        return False


def terms_out_of_date(user) -> bool:
    """Rule 2: the member accepted community terms whose version is no longer current.

    Read from the member's ``CommunityMemberProfile`` the way
    ``community_chat.onboarding.onboarding_payload`` reads it. A member who
    never accepted any version (no profile, or an empty version) is not asked
    here: admission already handles that.
    """
    current = str(getattr(settings, "COMMUNITY_CHAT_MEMBERSHIP_POLICY_VERSION", "") or "")
    if not current or not getattr(user, "pk", None):
        return False
    try:
        from community_chat.models import CommunityMemberProfile
        accepted = (CommunityMemberProfile.objects.filter(user_id=user.pk, adult_confirmed_at__isnull=False)
                    .values_list("policy_version", flat=True).first())
    except Exception:
        logger.warning("founder_journey_terms_unavailable user=%s", getattr(user, "pk", None), exc_info=True)
        return False
    return bool(accepted) and accepted != current


# ---------------------------------------------------------------------------
# Run facts


def _result(run):
    return _mapping(getattr(run, "result", None))


def _request(run):
    return _mapping(getattr(run, "run_request", None))


def failure_class(run) -> str:
    """The run's registry failure class (``needs_user``, ``transient``, ...), or ''."""
    result = _result(run)
    failure = _mapping(result.get("failure"))
    return str(result.get("failure_class") or failure.get("failure_class") or "").strip()


def registry_action_id(run) -> str:
    """The registry action a stopped run names, or ''."""
    from .founder_journey_alerts import run_action_id
    return run_action_id(_result(run))


def _support_code(run):
    result = _result(run)
    failure = _mapping(result.get("failure"))
    for value in (result.get("failure_fingerprint"), failure.get("fingerprint"), result.get("failure_occurrence_id"),
                  failure.get("occurrence_id")):
        if isinstance(value, str) and value.strip():
            return value.strip()[:128]
    return None


def is_hidden_run(run) -> bool:
    """A superseded (switch-topic), discarded or deleted run is skipped as the latest run."""
    from .run_cancellation import hidden_by_draft_delete
    result = _result(run)
    if str(result.get("cancellation_reason") or "") in HIDDEN_CANCELLATIONS and run.status == "cancelled":
        return True
    return hidden_by_draft_delete(run.status, result)


def is_owner_cancel(run) -> bool:
    """An owner's own cancel, which is never a failure to explain."""
    if run.status != "cancelled":
        return False
    result = _result(run)
    if "cancellation_reason" in result:
        return result.get("cancellation_reason") in OWNER_CANCELLATIONS or result.get("cancelled_by") == "owner"
    return not (run.error or "")


# Website actions that cancel in-flight runs (website_connections.transition_connection
# records the action as ``cancellation_transition``). Pause and cleanup never stop a run.
STOP_TRANSITIONS = frozenset({"disconnect", "reconnect", "reset", "revoke", "purge"})
# website_operations.cancel_operation: Stop on a website operation, or the
# system fencing a superseded prepare child (a newer setup run replaces it).
OPERATION_CANCEL_ERROR = "Website operation cancelled."


def is_owner_initiated_stop(run) -> bool:
    """A stop that is not ours to fix: never "We're fixing this".

    The owner's own cancel, a run stopped by a website action (Clear saved
    setup, disconnect, reconnect, revoke, purge) or a cancelled website
    operation (the owner's Stop, or a superseded prepare child). This is a read
    projection only: system_stopped_runs still treats a transition stop as a
    system stop for its restart or notice, and staff alerts are unchanged.
    """
    if is_owner_cancel(run):
        return True
    if run.status != "cancelled":
        return False
    result = _result(run)
    if result.get("cancelled_by") == "staff":
        return False
    # The recorded facts answer first; only an unrecorded stop needs a lookup.
    if result.get("cancellation_transition") in STOP_TRANSITIONS:
        return True
    if str(run.error or "").strip() == OPERATION_CANCEL_ERROR:
        return True
    # An authoritative run is cancelled through the transition's operation, and
    # its receipt carries no transition: the operation's cancel list names it.
    from .system_stopped_runs import transition_for
    return transition_for(run) in STOP_TRANSITIONS


def is_stale_setup_run(run, connection, config=None) -> bool:
    """A stopped setup run that a later reset, reconnect or disconnect left behind.

    Every transition that stops runs bumps the connection generation, so a
    stopped setup run bound to an older generation belongs to a setup the owner
    started over. A run the shallow reset tombstoned (``excludedRunIds``) counts
    too. Legacy runs with neither fact are left to :func:`is_owner_initiated_stop`.
    """
    if run is None or run.workflow not in SETUP_WORKFLOWS or run.status not in SETUP_STOPPED_STATUSES | {"blocked"}:
        return False
    if config is not None:
        from .article_setup_reset import article_setup_reset_excluded_run_ids
        if str(run.run_id or "").strip() in article_setup_reset_excluded_run_ids(config):
            return True
    if connection is None:
        return False
    request = _mapping(run.run_request)
    bound = request.get("website_connection_id")
    if bound and str(bound) != str(connection.pk):
        # Another connection's generation is not comparable.
        return False
    generation = request.get("connection_generation")
    return type(generation) is int and generation < connection.generation


def is_retrying(run) -> bool:
    """A failed or blocked run that Content Factory will run again (not terminal)."""
    if run.status not in FAILED_STATUSES:
        return False
    from .run_state import reliability_presentation
    return reliability_presentation(_result(run), status=run.status).get("nextAction") == "automatic_retry"


def latest_article_run(organization):
    """The newest article run that is not superseded, discarded or a publish child, or None."""
    from workflow_runs.models import ContentFactoryRun
    from .run_state import ARTICLE_WORKFLOWS
    from .vibe_marketing_views import _is_publish_child_run
    runs = (ContentFactoryRun.objects.filter(organization_id=organization.pk, workflow__in=ARTICLE_WORKFLOWS)
            .order_by("-created_at", "-id")[:LATEST_RUN_SCAN])
    for run in runs:
        if is_hidden_run(run) or _is_publish_child_run(run):
            continue
        return run
    return None


def delivery_mode(run) -> str:
    """The run's delivery mode as recorded on its result, else as requested."""
    result, request = _result(run), _request(run)
    return str(result.get("delivery_mode") or request.get("resolved_delivery_mode")
               or request.get("delivery_mode") or "").strip()


def posted_record(config, run_id) -> dict:
    """IF-P1-13 ``founder_posted_articles[run_id]`` read as JSON (written by be-draft)."""
    strategy = getattr(config, "pillar_strategy", None)
    records = _mapping(strategy.get(cohorts.POSTED_ARTICLES_KEY)) if isinstance(strategy, dict) else {}
    return _mapping(records.get(str(run_id)))


def copied_or_posted(config, run_id) -> bool:
    """True when the founder copied this draft or posted its link (IF-P1-13): the run is done."""
    record = posted_record(config, run_id)
    return bool(record.get("copiedAt") or record.get("url"))


def _run_started_at(run):
    started = None
    try:
        started = min((step.started_at for step in run.steps.all() if step.started_at), default=None)
    except Exception:
        started = None
    return started or run.created_at


def _median_seconds(run, now):
    from .run_queue_position import _cached_median_run_seconds
    queue_name = str(_result(run).get("queue_name") or "").strip()
    if not queue_name:
        return None
    try:
        return _cached_median_run_seconds(queue_name, now=now)
    except Exception:
        logger.warning("founder_journey_median_unavailable run=%s", run.run_id, exc_info=True)
        return None


def _rounded_eta(seconds):
    """Round up to whole minutes so the ETag stays stable within a minute."""
    if seconds is None:
        return None
    return minutes(seconds) * 60


def writing_facts(run, *, now) -> dict:
    """Queue position, ETA and slowness of an in-flight article run."""
    from .run_queue_position import queue_position_payload
    queue = queue_position_payload(run, now=now) if run.status == "queued" else {}
    p50 = _median_seconds(run, now)
    slow_after = min(2 * p50, SLOW_AFTER_CAP_SECONDS) if p50 else SLOW_AFTER_CAP_SECONDS
    elapsed = max(0.0, (now - _run_started_at(run)).total_seconds())
    retrying = is_retrying(run)
    if queue.get("queuePosition"):
        eta = queue.get("queueEtaSeconds")
    elif p50:
        eta = max(0.0, p50 - elapsed)
    else:
        eta = None
    return {"queuePosition": queue.get("queuePosition"), "etaSeconds": _rounded_eta(eta),
            "slow": retrying or elapsed > slow_after, "retrying": retrying}


# ---------------------------------------------------------------------------
# Money


def _refund_case(run) -> str:
    """'refunded', 'refund_pending' or 'none', read from the run's points ledger rows."""
    from roo.models import Ledger
    key = str(_request(run).get("client_request_id") or "").strip()
    if not key:
        return "none"
    charged = Ledger.objects.filter(idempotency_key=f"content_factory:charge:{key}", kind="SPEND").exists()
    if not charged:
        return "none"
    if Ledger.objects.filter(idempotency_key=f"content_factory:refund:{key}", kind="REFUND").exists():
        return "refunded"
    return "refund_pending"


def article_price_and_balance(organization, user) -> tuple[int, int]:
    """The article price for this founder and their spendable balance in points."""
    from .vibe_marketing_views import _roo_points_balance_for_user, get_content_factory_article_cost_points
    try:
        price = int(get_content_factory_article_cost_points(organization.domain, user=user) or 0)
    except Exception:
        logger.warning("founder_journey_price_unavailable org=%s", organization.pk, exc_info=True)
        price = 0
    try:
        balance = int(_roo_points_balance_for_user(user) or 0)
    except Exception:
        logger.warning("founder_journey_balance_unavailable org=%s", organization.pk, exc_info=True)
        balance = 0
    return price, balance


# ---------------------------------------------------------------------------
# Website facts


def _site_profile(config) -> dict:
    strategy = getattr(config, "pillar_strategy", None)
    state = _mapping(strategy.get(cohorts.FIRST_PROFILE_KEY)) if isinstance(strategy, dict) else {}
    return _mapping(state.get("siteProfile"))


def _https_or_none(value):
    text = str(value or "").strip()
    return text if text.startswith("https://") and len(text) <= 2048 else None


def _connection(organization):
    from .website_models import WebsiteConnection
    return WebsiteConnection.objects.filter(organization_id=organization.pk).order_by("-updated_at").first()


def _setup_run(organization, run_id=None):
    from workflow_runs.models import ContentFactoryRun
    runs = ContentFactoryRun.objects.filter(organization_id=organization.pk, workflow__in=SETUP_WORKFLOWS)
    if run_id:
        return runs.filter(run_id=run_id).first()
    return runs.order_by("-created_at", "-id").first()


def _page_policy(receipt):
    """The page policy the founder's recorded setup consent names, or None."""
    answers = _mapping(_mapping(_mapping(_mapping(receipt).get("goal")).get("consent")).get("answers"))
    policy = answers.get("page_policy")
    return policy if policy in {"pick", "explicit", "auto"} else None


def _website_journey_facts(*, organization, company, config, user, connection, latest_run_at):
    """The few website-journey facts the founder journey needs, cached per org for 15 s.

    Only called when a WebsiteConnection exists. Capabilities are read with
    ``allow_probe=False``; any error means no facts (the setup asks then come
    from the setup run alone).
    """
    key = (f"{WEBSITE_CACHE_PREFIX}{organization.pk}:{getattr(connection, 'configuration_version', 0)}:"
           f"{latest_run_at.isoformat() if latest_run_at else ''}")
    try:
        cached = cache.get(key)
    except Exception:
        cached = None
    if isinstance(cached, dict):
        return cached
    facts = {"operation": None, "setupPullRequest": None, "sourceSha": None, "canGenerateArticle": False}
    try:
        from founder_tools.services import FounderCompanyContext
        from .vibe_marketing_views import _article_capabilities_for_context
        from .website_journey import journey_for_context
        context = FounderCompanyContext(profile=company.profile, company=company, organization=organization)
        capabilities = _article_capabilities_for_context(context, config, allow_probe=False)
        journey = journey_for_context(context, config, capabilities=capabilities, owner_view=True)
        operation = _mapping(journey.get("operation"))
        receipt = _mapping(operation.get("receipt"))
        user_action = _mapping(receipt.get("user_action"))
        pull_request = _mapping(journey.get("setupPullRequest"))
        facts = {
            "operation": {"state": operation.get("state"), "failureClass": receipt.get("failure_class"),
                          "actionId": user_action.get("id"), "url": _https_or_none(user_action.get("url")),
                          "pagePolicy": _page_policy(receipt)}
            if operation else None,
            "setupPullRequest": {"runId": pull_request.get("runId"), "prUrl": _https_or_none(pull_request.get("prUrl"))}
            if pull_request else None,
            "sourceSha": str(_mapping(journey.get("repository")).get("observedSourceSha") or "") or None,
            "canGenerateArticle": bool(_mapping(journey.get("capabilities")).get("canGenerateArticle")),
        }
    except Exception:
        logger.warning("founder_journey_website_facts_unavailable org=%s", organization.pk, exc_info=True)
    try:
        cache.set(key, facts, WEBSITE_CACHE_SECONDS)
    except Exception:
        pass
    return facts


def publish_automatically(*, organization, marker, connection, setup_run) -> str:
    """``unavailable``, ``available``, ``in_progress`` or ``on`` (IF-P1-03).

    ``in_progress`` only while a setup run is going or awaiting its approval,
    or a connection is still being verified. A stopped setup, a disconnected,
    revoked or paused connection, or a verified site the owner never approved
    for publishing is ``available``: nothing is underway.
    """
    from .website_models import WebsiteConnection
    if not cohorts.organization_has_website(organization):
        return "unavailable"
    verified = cohorts.has_connected_website(organization)
    if marker.get("publishAutomatically") and verified:
        return "on"
    if setup_run is not None and setup_run.status not in SETUP_STOPPED_STATUSES | {"completed"}:
        return "in_progress"
    if connection is None or verified:
        return "available"
    if connection.state != WebsiteConnection.State.CONNECTED:
        return "available"
    if setup_run is not None and setup_run.status in SETUP_STOPPED_STATUSES:
        return "available"
    return "in_progress"


def _github_return(marker, now):
    value = _mapping(marker.get("githubReturn"))
    reason, at = value.get("reason"), parse_datetime(str(value.get("at") or ""))
    if not reason or at is None or timezone.is_naive(at) or now - at > GITHUB_RETURN_WINDOW or at > now + timedelta(minutes=1):
        return None
    return {"reason": str(reason), "at": str(value.get("at"))}


# ---------------------------------------------------------------------------
# Shape helpers


def _copy(case, **values):
    headline, body, label = COPY[case]
    fill = (lambda text: text.format(**values) if text else text)
    return fill(headline), fill(body), fill(label)


def _with_email_clause(case, body, notify):
    if notify and case in EMAIL_CLAUSE_CASES and body:
        return f"{body} {EMAIL_CLAUSE}"
    return body


def _action(ask, label, url=None):
    if ask not in FOUNDER_ASKS:
        raise ValueError(f"Unknown founder ask: {ask}")
    return {"id": ask, "label": label, "url": url}


def _next(kind, label, *, run_id=None, url=None):
    if kind not in NEXT_KINDS:
        raise ValueError(f"Unknown next kind: {kind}")
    return {"kind": kind, "label": label, "runId": run_id, "url": url}


def _decide(stage, state, case, *, action=None, next_kind=None, run_id=None, holding=None, url=None,
            notify=False, support_code=None, **values):
    headline, body, label = _copy(case, **values)
    body = _with_email_clause(case, body, notify)
    decision = dict(stage=stage, state=state, headline=headline, body=body, holdingReason=holding,
                         action=_action(action, label, url) if action else None,
                         next=_next(next_kind, label, run_id=run_id, url=url if next_kind == "view_article" else None)
                         if next_kind and label else None,
                         runId=run_id, supportCode=support_code)
    return decision


# ---------------------------------------------------------------------------
# The projection


def _staff_fixing_quality(run) -> bool:
    """True while the run's exhausted hosted quality hold is staff-owned (staff_fixing).

    Only while staff alerts are on: without them nobody is told to fix it, and
    the founder keeps their review with the unalerted copy.
    """
    from .hosted_quality_state import staff_fixing
    if not getattr(settings, "ARTICLES_FOUNDER_JOURNEY_ALERTS_ENABLED", False):
        return False
    return staff_fixing(_mapping(getattr(run, "result", None)).get("article_preview_quality"))


def _audience_known(organization, config, facts) -> bool:
    from .content_first_article import audience_for
    return audience_for(organization, config, facts) is not None


def project_founder_journey(organization, *, user, company, now=None, run_id=None, include_setup=False,
                            onboarding=False) -> dict:
    """The IF-P1-03 journey body for this company, with its ``etag``.

    ``onboarding`` (the client sent ``?onboarding=3``) adds the v3 onboarding
    block and the ``confirm_profile`` ask while ``MY_STARTUP_ONBOARDING_V3_ENABLED``
    is on; otherwise the body is unchanged.

    A legacy organisation (``is_new_journey`` false) returns the legacy body
    before any read beyond the cohort marker. With ``include_setup`` (the
    client sent ``?setup=1``) both bodies carry the E6 ``setup`` state; the
    legacy one reads only the setup facts for it, never the article or
    entitlement state.
    """
    company_id = str(getattr(company, "pk", "") or "")
    if organization is None or not cohorts.is_new_journey(organization):
        from .p2_foundation import p2_applies
        if organization is None or not p2_applies(organization):
            setup = None
            if include_setup and organization is not None:
                from .founder_setup_state import setup_state
                setup = setup_state(organization, company=company, user=user)
            payload = legacy_payload(company_id, setup=setup)
            if getattr(user, "is_staff", False) and getattr(settings, "MY_STARTUP_STAFF_CONSOLE_ENABLED", False):
                payload["staffConsole"] = True
                return _with_etag(payload)
            return payload
    config = cohorts._config_for(organization) or cohorts._EmptyConfig
    now = now or timezone.now()
    from .activation import first_article_capability
    from .first_article_entitlement import entitled_request, entitlement_state
    marker = cohorts.read_marker(organization, config) or {}
    entitlement = entitlement_state(organization, user, config=config, now=now)
    first_article = first_article_capability(entitlement)
    notify = draft_ready_notifications(organization, user)
    has_website = cohorts.organization_has_website(organization)
    connection = _connection(organization)
    setup_run = _setup_run(organization)
    site = _site_profile(config)
    if run_id is not None:
        import re
        from django.http import Http404
        from workflow_runs.models import ContentFactoryRun
        from .run_state import ARTICLE_WORKFLOWS
        if not isinstance(run_id, str) or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.:-]{0,99}", run_id):
            raise Http404
        run = ContentFactoryRun.objects.filter(organization_id=organization.pk, run_id=run_id,
            workflow__in=ARTICLE_WORKFLOWS | set(SETUP_WORKFLOWS)).first()
        if run is None or is_hidden_run(run):
            raise Http404
        setup_run = run if run.workflow in SETUP_WORKFLOWS else None
    else:
        run = latest_article_run(organization)
    from founder_articles import runs as saved_articles
    run, article = saved_articles.shown(run, someone_waits=run_id is not None)
    facts = {"etaSeconds": None, "queuePosition": None, "switchTopicAvailable": False}

    def being_written():
        return _writing_decision(run, facts, organization=organization, user=user, company=company, config=config,
                                 first_article=first_article, notify=notify, now=now)

    # An article with a page of its own says itself how it stands.
    decision = own_words = _published_article(run, article)
    if decision is None and saved_articles.marked(run) and run.status in ACTIVE_STATUSES:
        decision = own_words = being_written()
    if decision is None:
        decision = _files_only_delivery(organization, run)

    from . import founder_journey_p2 as p2
    from .p2_foundation import policy_v2_applies, p2_applies
    p2_active = p2_applies(organization)
    from .run_reconciliation import authoritative_run
    from .founder_draft_views import is_delivered_article
    if (decision is None and run is not None and run.status in {"failed", "blocked", "cancelled", "denied"}
            and authoritative_run(run) and is_delivered_article(run)):
        # A later execution stop cannot revoke the independently earned body.
        # This affects presentation only; the article DTO retains typed status.
        live = _live_article(organization, run)
        if live is not None and _https_or_none(live.live_url):
            decision = _decide("done", "done", "done_live", next_kind="view_article", run_id=run.run_id,
                url=_https_or_none(live.live_url))
        elif copied_or_posted(config, run.run_id):
            decision = _decide("done", "done", "done_copy_ready", next_kind="view_draft", run_id=run.run_id)
        else:
            decision = _decide("review", "your_turn", "review", action="review_draft", run_id=run.run_id)
    pending = _mapping(_mapping(_mapping(getattr(run, "result", None)).get("self_heal_v1")).get("pending_action"))
    if (decision is None and run is not None and pending.get("state") == "reconciliation_required"
            and run.status not in {"cancelled", "denied", "completed"}):
        decision = _decide("writing", "working", "still_working", next_kind="view_progress",
                           run_id=run.run_id, holding="slow")
    if decision is None and policy_v2_applies(organization):
        queue = writing_facts(run, now=now) if run is not None and run.status == "queued" else None
        decision = p2.run_decision(organization, run, config=config, user=user, now=now, queue=queue)
        if decision is None:
            decision = p2.run_decision(organization, setup_run, config=config, user=user, now=now)
        if decision is None and getattr(connection, "state", None) == "revoked":
            decision = p2.line("ask_authorize_github_revoked")
        if decision is not None and queue:
            facts["queuePosition"], facts["etaSeconds"] = queue["queuePosition"], queue["etaSeconds"]
        if decision is None and getattr(settings, "MY_STARTUP_TEAM_ENABLED", False):
            role = p2.optional("founder_tools.startup_team", "viewer_role", user, organization)
            pending = p2.optional("founder_tools.startup_team", "pending_request_count", organization, default=0)
            if role == "owner" and pending:
                decision = p2.line("ask_approve_join_request")

    if decision is None and terms_out_of_date(user):
        decision = _decide("first_article", "your_turn", "agree_terms", action="agree_terms")

    from . import startup_onboarding
    onboarding = bool(onboarding and startup_onboarding.enabled())
    unconfirmed = bool(onboarding and startup_onboarding.is_unconfirmed(
        organization, config=config, run=run, setup_run=setup_run, connection=connection,
        one_liner=_one_liner(organization)))
    # Members never confirm the owner's details.
    unconfirmed = unconfirmed and _viewer_is_owner(user, organization)
    if decision is None and unconfirmed:
        decision = _decide("website", "your_turn", "confirm_profile", action="confirm_profile",
                           url=f"/my-startup/start?company_id={company_id}")

    if decision is None and run is not None and failure_class(run) == "needs_user" \
            and run.status not in DELIVERED_STATUSES | ACTIVE_STATUSES:
        registry_action = registry_action_id(run)
        ask = founder_ask(registry_action)
        if ask in SETUP_ASKS:
            ask = None if ask == "approve_on_github" and not _pull_request_url(run) else ask
        if ask == "review_draft":
            decision = _decide("review", "your_turn", "review", action="review_draft", run_id=run.run_id)
        elif ask == "buy_points":
            price, balance = article_price_and_balance(organization, user)
            decision = _decide("writing", "your_turn", "buy_points", action="buy_points", run_id=run.run_id,
                               price=price, balance=balance, shortfall=max(1, price - balance))
        elif ask is not None:
            decision = _decide("writing", "your_turn", ask, action=ask, run_id=run.run_id,
                               url=_pull_request_url(run) if ask == "approve_on_github" else None)
        elif registry_action == DEPLOY_ACTION and DEPLOY_ACTION not in retired_actions():
            # A run stopped on deploy_site while the deploy link is on: the
            # host class's ask, never a silent Working on it (plan C14).
            decision = _deploy_decision(connection, stage="publishing", run_id=run.run_id)
        else:
            if registry_action in retired_actions():
                logger.info("founder_journey_retired_action org=%s action=%s", organization.pk, registry_action)
            decision = _decide("writing", "working", "still_working", next_kind="view_progress", run_id=run.run_id,
                               holding="slow")

    if decision is None and run is not None and (run.status in ACTIVE_STATUSES or is_retrying(run)):
        decision = being_written()

    if decision is None and run is not None and (
            (run.status in FAILED_STATUSES and not is_retrying(run))
            or (run.status == "cancelled" and not is_owner_initiated_stop(run))) \
            and not is_stale_setup_run(run, connection, config):
        price, _balance = article_price_and_balance(organization, user)
        support = _support_code(run)
        from .no_generic_stop import is_generic_stop
        # B10: the P1 path (policy V2 off or outside the cohort) applies the
        # same no-generic-stop rule as registry_policy.copy_id_for.
        prefix, state = ("fixing", "working") if is_generic_stop(run, organization) else ("failed", None)
        if entitled_request(_request(run)) and first_article["status"] == "available":
            decision = _decide("first_article", state, f"{prefix}_free", next_kind="write_first_article",
                               support_code=support)
        else:
            case = {"refunded": f"{prefix}_refunded", "refund_pending": f"{prefix}_refund_pending"}.get(
                "none" if entitled_request(_request(run)) else _refund_case(run), prefix)
            decision = _decide("first_article", state, case, next_kind="write_article", support_code=support,
                               price=price)

    if decision is None and run is not None and run.status in DELIVERED_STATUSES:
        mode = delivery_mode(run)
        from .founder_journey_contract import effective_approval_state
        approved = effective_approval_state(run) == "approved"
        if mode == "content_only":
            # A copied or posted draft is done (rule 9), after setup and publishing.
            if not copied_or_posted(config, run.run_id):
                decision = _decide("review", "your_turn", "review", action="review_draft", run_id=run.run_id)
        elif not approved and _staff_fixing_quality(run):
            # Plan A20: a quality hold on something MLAI generated, with repair
            # exhausted, is ours to fix (staff are alerted); the founder has no turn.
            decision = _decide("review", "working", "still_working", next_kind="view_progress",
                               run_id=run.run_id, holding="slow")
        elif not approved:
            decision = _decide("review", "your_turn", "review", action="review_draft", run_id=run.run_id)

    from .portable_drafts import portable_starts_for_all
    if decision is None and run is None and portable_starts_for_all() and (has_website or _one_liner(organization)):
        decision = _first_article_decision(organization=organization, company=company, config=config,
                                           user=user, first_article=first_article)
    if decision is None:
        decision = _setup_decision(organization=organization, company=company, config=config, user=user,
                                   marker=marker, connection=connection, setup_run=setup_run, run=run)

    if decision is None and connection is None:
        decision = _owner_request_decision(organization=organization, company=company, config=config,
                                           user=user, now=now)

    if decision is None:
        decision = _publishing_or_done(organization=organization, config=config, marker=marker, run=run,
                                       connection=connection)

    if decision is None and not has_website and not _one_liner(organization):
        decision = _decide("website", None, "website", next_kind="add_website")

    if decision is None and run is None:
        from .content_first_article import website_gate_open
        if not website_gate_open(organization):
            # GitHub-first onboarding: the guided setup (GitHub, readers,
            # authors, articles page) comes before any article is written.
            decision = _decide("website", None, "connect_github", next_kind="add_website")

    if decision is None:
        decision = _first_article_decision(organization=organization, company=company, config=config, user=user,
                                           first_article=first_article)

    if _mapping(decision.get("action")).get("id") == "approve_on_github":
        decided_id = decision.get("runId")
        decided_run = next((item for item in (run, setup_run)
                            if item is not None and decided_id and item.run_id == decided_id), setup_run)
        decision = _reviewer_decision(decision, connection=connection, run=decided_run)

    if policy_v2_applies(organization) and not decision.get("copyId") and decision is not own_words:
        ask = _mapping(decision.get("action")).get("id")
        if ask in {DEPLOY_ACTION, REVIEWER_ACTION} or ask in OWNER_REQUEST_ASKS:
            # The host class's (C14), the reviewer's (E8) or the owner
            # request's (E13) exact copy is the line: no P2 copy id replaces it.
            pass
        elif ask in FOUNDER_ASKS and ask not in ONBOARDING_ASKS:
            if ask == "buy_points":
                decision["copyId"] = "ask_buy_points"
            else:
                updated = p2.line("ask_" + ask, run=run if decision.get("runId") == getattr(run, "run_id", None) else setup_run)
                updated["runId"] = decision.get("runId")
                if updated.get("action") and decision.get("action"):
                    updated["action"]["url"] = decision["action"].get("url")
                decision = updated
        elif decision["state"] == "working":
            copy_id = "working_website_update" if decision["stage"] == "publishing" else "working_slow" if decision.get("holdingReason") == "slow" else "working"
            decision = p2.line(copy_id, run=run, notify=p2.emailable(organization, user))

    if run_id is not None:
        if saved_articles.marked(run) and is_owner_initiated_stop(run):
            from founder_articles import unwritten
            decision = unwritten.after_their_stop(run, decision)
        elif decision.get("runId") not in {None, run_id}:
            decision = _decide("writing", "working", "still_working", next_kind="view_progress", run_id=run_id)
        else:
            decision["runId"] = run_id
    payload = {
        "version": VERSION, "companyId": company_id, "cohort": cohorts.NEW_JOURNEY,
        "stage": decision["stage"], "state": decision["state"], "headline": decision["headline"],
        "body": decision["body"], "holdingReason": decision.get("holdingReason"), "action": decision["action"],
        "next": decision["next"], "runId": decision["runId"], "etaSeconds": facts["etaSeconds"],
        "queuePosition": facts["queuePosition"], "draftReadyNotifications": notify,
        "switchTopicAvailable": facts["switchTopicAvailable"], "githubReturn": _github_return(marker, now),
        "website": {
            "hasWebsite": has_website,
            "domain": organization.domain if has_website else None,
            "platform": str(site.get("platform") or "") or None,
            "blogUrl": _https_or_none(site.get("blogUrl")),
            "publishAutomatically": publish_automatically(organization=organization, marker=marker,
                                                          connection=connection, setup_run=setup_run),
        },
        "firstArticle": first_article,
        "pollAfterMs": _poll_after(decision),
        "supportCode": decision["supportCode"],
    }
    if p2_active:
        payload["emailable"] = p2.emailable(organization, user)
        if decision.get("copyId"):
            payload["copyId"] = decision["copyId"]
            payload.pop("holdingReason", None)
        if run is not None:
            count = p2.claims_count(run)
            if count:
                payload["claims"] = {"count": count}
            outcome = p2.optional("content_factory.no_delivery_refunds", "points_outcome", run)
            if outcome is not None:
                payload["pointsOutcome"] = outcome
            offer = p2.optional("content_factory.publish_reviewed_draft", "publish_offer", run)
            if offer:
                payload["publishOffer"] = offer
        current = run if run is not None and run.run_id == payload.get("runId") else setup_run
        if decision.get("copyId") in {"ask_approve_on_github_site_test", "done_copy_ready_ladder_exhausted"}:
            payload["developerNote"] = p2.developer_note(organization, current)
        if payload.get("action") and payload["action"]["id"] == "review_draft":
            payload["action"]["url"] = p2.destination(organization, company_id, run_id=payload.get("runId"), ask="review_draft")
        if getattr(settings, "MY_STARTUP_TEAM_ENABLED", False):
            role = p2.optional("founder_tools.startup_team", "viewer_role", user, organization)
            if role == "member":
                payload["viewerRole"] = "member"
            elif role == "owner":
                count = p2.optional("founder_tools.startup_team", "pending_request_count", organization)
                if type(count) is int:
                    payload["team"] = {"pendingRequests": count}
            bound = getattr(config, "website_connection", None)
            if bound and bound.organization_id == organization.pk and bound.state == "connected":
                name = str(getattr(bound.authorized_by, "first_name", "") or "").strip().split()
                if name and "@" not in name[0]:
                    payload["website"]["connectedBy"] = {"firstName": name[0][:100]}
    if article is not None and payload["runId"] == run.run_id:
        # It is read, changed and published on its own page.
        for step in filter(None, (payload["action"], payload["next"])):
            if (step.get("id") or step.get("kind")) in {"review_draft", "view_draft"}:
                step["url"] = saved_articles.address(article, company_id)
                if decision is not own_words:
                    payload["body"] = saved_articles.READY
    if getattr(user, "is_staff", False) and getattr(settings, "MY_STARTUP_STAFF_CONSOLE_ENABLED", False):
        payload["staffConsole"] = True
    if include_setup:
        from .founder_setup_state import setup_state
        payload["setup"] = setup_state(organization, company=company, config=config, user=user, marker=marker,
                                       connection=connection, setup_run=_setup_run(organization), read_runs=False)
    if onboarding:
        payload["onboarding"] = startup_onboarding.block(organization, config=config, user=user,
                                                         has_website=has_website, unconfirmed=unconfirmed)
    action_id = (payload["action"] or {}).get("id")
    logger.info("founder_journey_projection org=%s stage=%s state=%s action=%s", organization.pk,
                payload["stage"], payload["state"], action_id or "")
    # Keep every action, preview and stage intact. Only an accepted private
    # notice for this exact repair can change the explanation.
    if payload.get("state") == "working" and not payload.get("action") and payload.get("runId"):
        from .article_roo_alerts import SENT, acknowledged
        current = run if payload["runId"] == getattr(run, "run_id", None) else setup_run
        if payload["runId"] == getattr(current, "run_id", None) and acknowledged(site=connection, run=current):
            payload["body"] = SENT
    from .founder_journey_contract import enrich_journey
    payload = enrich_journey(payload, organization=organization, company=company, config=config,
        user=user, run=run, connection=connection, setup_run=setup_run)
    from .founder_journey_contract import validate_journey
    return validate_journey(_with_etag(payload))


def switch_topic_admissible(organization, *, user, company, run, config=None, now=None) -> bool:
    """Whether "Try a different topic (still free)" can be offered for this run (IF-P1-09).

    The card flag is on; the run is the original free first-article run the
    card started (its server-side ``first-article:{company}:`` request id, so
    the superseded stop is one the alert sweep knows to skip); and releasing
    its attempt would admit attempt 2 (attempts, account and daily caps). The
    button is never offered when the switch would cancel the run and then
    fail to start the next one.
    """
    from .first_article_entitlement import entitled_request, next_attempt_admissible
    if not getattr(settings, "ARTICLES_FIRST_ARTICLE_CARD_ENABLED", False) or run is None:
        return False
    request = _request(run)
    if not entitled_request(request) or request.get("original_billing_source_run_id"):
        return False
    prefix = f"first-article:{getattr(company, 'pk', '')}:"
    if not str(request.get("client_request_id") or "").startswith(prefix):
        return False
    return next_attempt_admissible(organization, user, run, config=config if getattr(config, "pk", None) else None,
                                   now=now)


def _poll_after(decision) -> int:
    if decision["stage"] == "publishing":
        return POLL_AFTER_MS["publishing"]
    return POLL_AFTER_MS.get(decision["state"], POLL_AFTER_MS[None])


def _pull_request_url(run):
    result = _result(run)
    for value in (result.get("pr_html_url"), result.get("pr_url"), _mapping(result.get("article_system_setup")).get("pr_url")):
        url = _https_or_none(value)
        if url and url.startswith("https://github.com/"):
            return url
    return None


def _viewer_is_owner(user, organization) -> bool:
    from founder_tools.services import organization_owner_user_id
    return bool(getattr(user, "pk", None)) and organization_owner_user_id(organization) == user.pk


def _one_liner(organization) -> str:
    from startup_updates.models import StartupProfile
    profile = StartupProfile.objects.filter(organization_id=organization.pk).only("short_description").first()
    return str(getattr(profile, "short_description", "") or "").strip()


def _setup_decision(*, organization, company, config, user, marker, connection, setup_run, run):
    """Rule 7: a website setup that asks the owner something."""
    from website_adapter import on_new_path
    if connection is None and setup_run is None or on_new_path(connection):
        return None
    approval = _mapping(marker.get("setupApproval"))
    owner_click = _requires_owner_click(organization)
    facts = (_website_journey_facts(organization=organization, company=company, config=config, user=user,
                                    connection=connection, latest_run_at=_latest_run_updated_at(organization))
             if connection is not None else {"operation": None, "setupPullRequest": None})
    if (owner_click and setup_run is not None and setup_run.status in SETUP_PREVIEW_READY_STATUSES
            and approval.get("runId") != setup_run.run_id):
        return _decide("setup", "your_turn", "approve_setup", action="approve_setup", run_id=setup_run.run_id)
    if approval.get("merge") == "manual":
        url = _manual_setup_pull_request_url(organization, approval.get("runId"), facts)
        if url:
            return _decide("setup", "your_turn", "approve_on_github", action="approve_on_github",
                           run_id=approval.get("runId"), url=url)
    if setup_run is not None and failure_class(setup_run) == "needs_user":
        ask = founder_ask(registry_action_id(setup_run))
        if ask in SETUP_ASKS:
            url = _pull_request_url(setup_run) if ask == "approve_on_github" else None
            if ask != "approve_on_github" or url:
                return _decide("setup", "your_turn", ask, action=ask, run_id=setup_run.run_id, url=url)
    operation = _mapping(facts.get("operation"))
    if operation.get("state") == "needs_user" and operation.get("failureClass") in (None, "", "needs_user"):
        ask = founder_ask(operation.get("actionId"))
        if ask in SETUP_ASKS:
            url = operation.get("url") or _mapping(facts.get("setupPullRequest")).get("prUrl")
            if ask != "approve_on_github" or url:
                return _decide("setup", "your_turn", ask, action=ask, url=url if ask == "approve_on_github" else None)
        elif (operation.get("actionId") == PAGE_CHOICE_ACTION
              and PAGE_CHOICE_ACTION not in retired_actions(page_policy=operation.get("pagePolicy"))):
            # The founder's consent says they choose the page: ask, never hide it.
            return _decide("setup", "your_turn", PAGE_CHOICE_ACTION, action=PAGE_CHOICE_ACTION)
        elif operation.get("actionId") == DEPLOY_ACTION and DEPLOY_ACTION not in retired_actions():
            # A preparation parked on "deploy your site" (plan C14).
            return _deploy_decision(connection, stage="setup")
        elif operation.get("actionId") in retired_actions(page_policy=operation.get("pagePolicy")):
            logger.info("founder_journey_retired_action org=%s action=%s", organization.pk, operation.get("actionId"))
    return None


def _owner_request_decision(*, organization, company, config, user, now):
    """Plan E13: the founder's pending GitHub organisation-owner request, never silent.

    Shown only to the founder who asked (another viewer keeps today's
    journey). While the owner has not approved, the ask carries the
    copyable owner link; an ambiguous or expired pickup falls back to the
    repository picker on the website step.
    """
    from integrations.services import github_owner_requests as owner_requests
    if getattr(config, "pk", None) is None:
        return None
    status = owner_requests.wait_status(config, now=now)
    if status is None or status.get("user_id") != getattr(user, "pk", None):
        return None
    if status["ask"] == OWNER_WAIT_ACTION:
        return _decide("setup", "your_turn", OWNER_WAIT_ACTION, action=OWNER_WAIT_ACTION,
                       url=owner_requests.owner_link())
    from urllib.parse import urlencode
    origin = str(getattr(settings, "COMMUNITY_CHAT_FRONTEND_URL", "") or "https://chat.mlai.au").rstrip("/")
    picker = (origin + "/my-startup/website?"
              + urlencode({"github": "multiple_repos", "company_id": str(getattr(company, "pk", "") or "")}))
    decision = _decide("setup", "your_turn", f"{REPOSITORY_PICKER_ACTION}_{status['state']}",
                       action=REPOSITORY_PICKER_ACTION, url=_https_or_none(picker))
    return decision


def _deploy_decision(connection, *, stage, run_id=None, staff_alerted=False):
    """The ``deploy_site`` ask with the copy for the connection's host class (plan C14)."""
    from .website_deploy_link import deploy_ask, host_class
    from .website_live_status import summary, watch_for
    watch = summary(watch_for(connection)) if connection is not None else None
    host = (watch or {}).get("hostClass") or (host_class(connection) if connection is not None else "unknown")
    ask = deploy_ask(host, staff_alerted=staff_alerted or bool((watch or {}).get("staffAlerted")))
    decision = _decide(stage, "your_turn", DEPLOY_ACTION, action=DEPLOY_ACTION, run_id=run_id, url=ask["url"])
    decision.update(headline=ask["headline"], body=ask["body"])
    decision["action"]["label"] = ask["label"]
    return decision


def _reviewer_decision(decision, *, connection, run):
    """``approve_on_github`` becomes ``send_pr_to_reviewer`` when the founder cannot merge alone (plan E8).

    Only the ask changes. Merging still re-reads the live branch policy and
    merges the exact validated head; GitHub still enforces protection.
    """
    from .website_repository_selection import reviewer_ask, reviewer_needed
    # P2 already worded this as GitHub's required approval (the article merge
    # worker's BRANCH_PROTECTION_APPROVAL_REQUIRED, possibly on a published
    # child run that is not ``run``).
    protected = decision.get("copyId") == "ask_approve_on_github_protected"
    if not (protected or reviewer_needed(connection, run)):
        return decision
    url = _mapping(decision.get("action")).get("url")
    ask = reviewer_ask(connection, url=url)
    if not ask["url"]:
        return decision
    updated = _decide(decision.get("stage") or "setup", "your_turn", REVIEWER_ACTION, action=REVIEWER_ACTION,
                      run_id=decision.get("runId"), url=ask["url"])
    updated.update(headline=ask["headline"], body=ask["body"])
    updated["action"]["label"] = ask["label"]
    return updated


def _article_not_live(organization, run, now=None):
    """The merged article of ``run`` whose page is still not live past the bound, or ``None``.

    Only a merge into the default branch counts, so a draft, a review or an
    open pull request is never held by the live check.
    """
    from .website_deploy_link import article_live_state, enabled
    if not enabled() or run is None:
        return None
    from .models import ArticlePublishStatus
    from .website_removal_manifest import current_articles
    article = (current_articles(organization).filter(source_run_id=run.run_id)
               .exclude(publish_status=ArticlePublishStatus.LIVE).order_by("-created_at").first())
    if article is None:
        return None
    state = article_live_state(article, now=now)
    return article if state and state["state"] == "not_live" else None


def _manual_setup_pull_request_url(organization, run_id, facts):
    """The setup pull request the owner chose to review on GitHub, while it still waits there (rule 7).

    An approved setup run completes as soon as its pull request opens, so the
    run's status alone never says the ask is over. It is over, and this
    returns None, when any of these holds:

    - the website's articles target is verified (whatever merged the setup);
    - the website journey reports its open setup pull request, and it is
      another run's;
    - the run no longer records an open pull request (merged, or closed as
      ``pr_closed`` by the merge status check);
    - the repository has moved on from the source the setup was built on: a
      stale pull request, or one the owner merged together with other changes,
      which the website journey scans as an external change.

    A pull request closed on GitHub and not yet recorded, on an unchanged
    branch, still counts as open here, as it does on the website journey.
    """
    from .website_connections import setup_pr_open
    if not run_id or cohorts.has_connected_website(organization):
        return None
    pull_request = _mapping(facts.get("setupPullRequest"))
    if pull_request:
        if pull_request.get("runId") != run_id:
            return None
        if _https_or_none(pull_request.get("prUrl")):
            return pull_request.get("prUrl")
    approved_run = _setup_run(organization, run_id)
    if approved_run is None or not setup_pr_open(approved_run):
        return None
    observed = str(facts.get("sourceSha") or "")
    if observed and observed != str(_request(approved_run).get("expected_source_sha") or ""):
        return None
    return _pull_request_url(approved_run)


def _latest_run_updated_at(organization):
    from workflow_runs.models import ContentFactoryRun
    return (ContentFactoryRun.objects.filter(organization_id=organization.pk).order_by("-updated_at")
            .values_list("updated_at", flat=True).first())


def _live_article(organization, run=None):
    from .models import ArticlePublishStatus
    from .website_removal_manifest import current_articles
    articles = current_articles(organization).filter(publish_status=ArticlePublishStatus.LIVE,
                                             live_url__isnull=False).exclude(live_url="")
    if run is not None:
        articles = articles.filter(source_run_id=run.run_id)
    return articles.order_by("-live_verified_at", "-published_at").first()


def _writing_decision(run, facts, *, organization, user, company, config, first_article, notify, now):
    """What a founder hears while an article is written. ``facts`` takes the numbers that go beside it."""
    from founder_articles import progress, runs as saved_articles

    writing, own_page = writing_facts(run, now=now), saved_articles.marked(run)
    doing = progress.doing(run) if own_page else ""
    facts["etaSeconds"], facts["queuePosition"] = writing["etaSeconds"], writing["queuePosition"]
    facts["switchTopicAvailable"] = bool(
        writing["slow"] and first_article["attemptsUsed"] < first_article["attemptsAllowed"]
        and switch_topic_admissible(organization, user=user, company=company, run=run, config=config, now=now))
    if own_page:
        case = ("article_waiting" if writing["queuePosition"] else "article_starting" if not doing
                else "article_writing_slow" if writing["slow"] else "article_writing")
    elif writing["retrying"]:
        case = "writing_retrying"
    elif writing["slow"]:
        case = "writing_slow"
    elif writing["queuePosition"]:
        case = "writing_queued" if writing["etaSeconds"] is not None else "writing_queued_no_eta"
    else:
        case = "writing_running" if writing["etaSeconds"] is not None else "writing_running_no_eta"
    return _decide("writing", "working", case, next_kind="view_progress", run_id=run.run_id,
                   holding="slow" if writing["slow"] and not own_page else None, notify=notify,
                   ordinal=ordinal(writing["queuePosition"] or 1), minutes=minutes(writing["etaSeconds"] or 0), doing=doing)


def _published_article(run, article):
    """How far an article is that the founder published from its own page. None for every other run."""
    from founder_articles.website import progress_of

    found = progress_of(article) if article is not None else None
    if not found:
        return None
    if found["state"] == "live":
        url = _https_or_none(found["link"])
        return _decide("done", "done", "done_live", next_kind="view_article" if url else "view_draft", run_id=run.run_id, url=url)
    if found["state"] == "publishing":
        return _decide("publishing", "working", "publishing_article", next_kind="view_draft", run_id=run.run_id)
    theirs = {"action": "review_draft"} if found["state"] == "needs_you" else {"next_kind": "view_draft"}
    stopped = _decide("publishing", "your_turn" if found["state"] == "needs_you" else "working", "publishing_stopped", run_id=run.run_id, **theirs)
    return {**stopped, "body": found["words"]}


def _files_only_delivery(organization, run):
    from .run_state import ARTICLE_WORKFLOWS
    from .website_content_files import run_delivered_as_content_files
    if run is None or run.workflow not in ARTICLE_WORKFLOWS or not run_delivered_as_content_files(run):
        return None
    result = _result(run)
    receipt = _mapping(result.get("content_files_delivery"))
    pr_url = _pull_request_url(run) or _https_or_none(receipt.get("pr_url"))
    if not pr_url or not pr_url.startswith("https://github.com/"):
        return None
    live = _live_article(organization, run)
    live_url = _https_or_none(getattr(live, "live_url", None))
    if live_url:
        return _decide("done", "done", "done_live", next_kind="view_article",
                       run_id=run.run_id, url=live_url)
    return _decide("done", "done", "done_files", next_kind="view_draft", run_id=run.run_id)


def _publishing_or_done(*, organization, config, marker, run, connection):
    """Rules 8 and 9: publishing while the site updates, then done."""
    from .founder_journey_contract import effective_approval_state
    if run is not None and run.status in DELIVERED_STATUSES and effective_approval_state(run) == "approved" \
            and delivery_mode(run) != "content_only":
        live = _live_article(organization, run)
        if live is None:
            not_live = _article_not_live(organization, run)
            if not_live is not None:
                # Plan C14: merged, but the live site has not shown it past the
                # bound. The founder gets the host's step; "our team has been
                # told" only once the staff alert for this merge is queued.
                from .founder_stuck_alerts import article_not_live_alerted
                return _deploy_decision(connection, stage="publishing", run_id=run.run_id,
                                        staff_alerted=article_not_live_alerted(not_live))
            return _decide("publishing", "working", "publishing", holding="website_update", run_id=run.run_id)
        return _decide("done", "done", "done_live", next_kind="view_article", run_id=run.run_id,
                       url=_https_or_none(live.live_url))
    approval = _mapping(marker.get("setupApproval"))
    if approval.get("merge") == "auto" and approval.get("runId") and not cohorts.has_connected_website(organization):
        approved_run = _setup_run(organization, approval.get("runId"))
        if approved_run is None or approved_run.status not in SETUP_STOPPED_STATUSES:
            return _decide("publishing", "working", "publishing", holding="website_update")
    if run is not None and run.status in DELIVERED_STATUSES:
        live = _live_article(organization, run)
        if live is not None and _https_or_none(live.live_url):
            return _decide("done", "done", "done_live", next_kind="view_article", run_id=run.run_id,
                           url=_https_or_none(live.live_url))
        if delivery_mode(run) == "content_only" and copied_or_posted(config, run.run_id):
            return _decide("done", "done", "done_copy_ready", next_kind="view_draft", run_id=run.run_id)
    if run is None:
        live = _live_article(organization)
        if live is not None and _https_or_none(live.live_url):
            return _decide("done", "done", "done_live", next_kind="view_article", url=_https_or_none(live.live_url))
    return None


def _first_article_decision(*, organization, company, config, user, first_article):
    """Rules 11 and 12: the first-article stage."""
    from .content_first_article import first_topic, profile_facts
    facts = profile_facts(company, organization, config)
    if not _audience_known(organization, config, facts):
        return _decide("first_article", "your_turn", "describe_customer", action="describe_customer")
    if first_article.get("limit") == "daily_cap":
        return _decide("first_article", None, "daily_cap", holding="busy_today")
    if first_article.get("free"):
        topic = first_topic(organization=organization, company=company, config=config, facts=facts)
        if topic:
            return _decide("first_article", None, "first_free_topic", next_kind="write_first_article",
                           topic=topic["title"])
        return _decide("first_article", None, "first_free", next_kind="write_first_article")
    price, balance = article_price_and_balance(organization, user)
    if balance >= price:
        return _decide("first_article", None, "first_paid", next_kind="write_article", price=price)
    return _decide("first_article", "your_turn", "buy_points", action="buy_points", price=price, balance=balance,
                   shortfall=max(1, price - balance))
