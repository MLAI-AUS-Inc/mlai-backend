"""Where a founder stands with their startup, in one answer that every app shows as it is.

One poll replaces the dashboard's parallel reads. It says which stage the founder is at, which of the 3 states that is
(Working on it, Your turn, Done), and the single next button: an ask when it is the founder's turn, otherwise one next
step. The words come from here, and the apps show them verbatim.

A website has a page of its own in the apps (``website_adapter``), and an article says itself how it stands
(``founder_articles``). Here is only what comes next. An article that is under way keeps the card. When none is, and something
goes on at the website or waits for its founder, the card is about that, in the words of ``website_adapter.shown_home``.
"""
from __future__ import annotations

import hashlib
import logging
import math
import re
from datetime import timedelta

from django.conf import settings
from django.utils import timezone
from django.utils.dateparse import parse_datetime

from . import founder_journey_cohort as cohorts

logger = logging.getLogger(__name__)

VERSION = 1

# What a founder can be asked. Nothing else is ever sent as action.id.
# ``waiting_github_owner_approval`` and its fallback ``choose_repository`` are
# the founder's GitHub organisation-owner request (plan E13). ``confirm_profile``
# is sent only to clients that opt in with ?onboarding=3 (startup_onboarding).
FOUNDER_ASKS = ("review_draft", "describe_customer", "agree_terms", "authorize_github", "buy_points",
                "approve_join_request", "waiting_github_owner_approval", "choose_repository", "confirm_profile")
NEXT_KINDS = ("add_website", "write_first_article", "write_article", "view_progress", "view_draft", "view_article")

# Plan E13: a pending GitHub organisation-owner request, and its picker fallback.
OWNER_WAIT_ACTION = "waiting_github_owner_approval"
REPOSITORY_PICKER_ACTION = "choose_repository"

POLL_AFTER_MS = {"working": 5000, "publishing": 15000, "your_turn": 30000, None: 30000, "done": 60000}
SLOW_AFTER_CAP_SECONDS = 1800
GITHUB_RETURN_WINDOW = timedelta(minutes=15)
# How long an article that couldn't be written keeps the card from their website.
UNWRITTEN_FOR = timedelta(days=1)
LATEST_RUN_SCAN = 20

ACTIVE_STATUSES = frozenset({"queued", "running", "processing", "pending", "starting", "in_progress",
                             "awaiting_delivery_mode", "awaiting_confirmation"})
HIDDEN_CANCELLATIONS = frozenset({"superseded", "article_discarded", "draft_deleted"})
OWNER_CANCELLATIONS = frozenset({"owner_cancelled", "draft_deleted", "article_discarded"})

# Founder copy (exact strings; no em or en dashes).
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
    "buy_points": ("This article uses {price} points. You have {balance}.", None, "Get {shortfall} more points"),
    "confirm_profile": ("Confirm your startup's name and what you do",
                        "We've filled in what we could from your website. It takes about a minute.", "Check details"),
    # {doing} is the line that the article's progress page is at.
    "article_waiting": ("Your article is on its way", "You're {ordinal} in line.", "See progress"),
    "article_starting": ("Your article is on its way", "We're about to start. Usually about {minutes} minutes in all.", "See progress"),
    "article_starting_no_eta": ("Your article is on its way", "We're about to start.", "See progress"),
    "article_writing": ("We're writing your article", "{doing}. Usually about {minutes} minutes in all.", "See progress"),
    "article_writing_no_eta": ("We're writing your article", "{doing}.", "See progress"),
    "article_writing_slow": ("We're writing your article", "{doing}. This one takes a little longer than usual.", "See progress"),
    "done_live": ("Your article is live!", None, "View article"),
    "private_edits": ("Your latest edits are private", "The earlier version is live on your website.", "Review changes"),
    # Published from its own page, which has the button for whatever there is to do.
    "publishing_article": ("Publishing…", "We'll tell you when it's live.", "Open your article"),
    "publishing_stopped": ("Your article isn't online yet", None, "Open your article"),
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
}
# Bodies that carry the email clause when the draft-ready outbox can email.
EMAIL_CLAUSE_CASES = frozenset({"article_waiting", "article_starting", "article_starting_no_eta", "article_writing",
                                "article_writing_no_eta", "article_writing_slow"})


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


def draft_ready_notifications(organization, user) -> bool:
    """IF-P1-11 ``can_notify``; an error means False."""
    from .founder_notification_outbox import can_notify
    try:
        return bool(can_notify(organization, user))
    except Exception:
        logger.warning("founder_journey_can_notify_failed org=%s", getattr(organization, "pk", None), exc_info=True)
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


def is_hidden_run(run) -> bool:
    """A superseded (switch-topic), discarded or deleted run is skipped as the latest run."""
    from .run_cancellation import hidden_by_draft_delete
    result = _result(run)
    if str(result.get("cancellation_reason") or "") in HIDDEN_CANCELLATIONS and run.status == "cancelled":
        return True
    return hidden_by_draft_delete(run.status, result)


def is_owner_initiated_stop(run) -> bool:
    """The founder stopped this run themselves, which is never a failure to explain."""
    if run.status != "cancelled":
        return False
    result = _result(run)
    if "cancellation_reason" in result:
        return result.get("cancellation_reason") in OWNER_CANCELLATIONS or result.get("cancelled_by") == "owner"
    return not (run.error or "")


def latest_article_run(organization):
    """The run of the newest article that wasn't thrown away or replaced, or None."""
    from founder_articles.runs import MARK
    from workflow_runs.models import ContentFactoryRun
    runs = (ContentFactoryRun.objects.filter(organization_id=organization.pk, **{f"run_request__{MARK}": True})
            .order_by("-created_at", "-id")[:LATEST_RUN_SCAN])
    return next((run for run in runs if not is_hidden_run(run)), None)


def _asked_for(organization, run_id):
    """The run whose page a founder looks at. Only an article's run has one."""
    from django.http import Http404
    from founder_articles.runs import marked
    from workflow_runs.models import ContentFactoryRun
    if not isinstance(run_id, str) or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.:-]{0,99}", run_id):
        raise Http404
    run = ContentFactoryRun.objects.filter(organization_id=organization.pk, run_id=run_id).first()
    if not marked(run) or is_hidden_run(run):
        raise Http404
    return run


def _run_started_at(run):
    started = None
    try:
        started = min((step.started_at for step in run.steps.all() if step.started_at), default=None)
    except Exception:
        started = None
    return started or run.created_at


def _rounded_eta(seconds):
    """Round up to whole minutes so the ETag stays stable within a minute."""
    if seconds is None:
        return None
    return minutes(seconds) * 60


def writing_facts(run, doing, *, now) -> dict:
    """An article's place in line, how long such an article usually takes, and whether this one takes longer.

    ``etaSeconds`` is the time one usually takes in all, because what is left of it can't be known. It is named only while
    it can still be true of this one: not when that time is over, and not while something holds the article up. In line it
    is the time until the article's turn.
    """
    from founder_articles import progress
    from .run_queue_position import queue_position_payload
    queue = queue_position_payload(run, now=now) if run.status == "queued" else {}
    usual, tried_again = 60 * (progress.usual_minutes() or 0), run.status in ("failed", "blocked")
    late = (now - _run_started_at(run)).total_seconds() > max(SLOW_AFTER_CAP_SECONDS, 1.5 * usual)
    fits = (now - run.created_at).total_seconds() < usual and not tried_again and (not doing or progress.moves(doing))
    in_line = queue.get("queuePosition")
    return {"queuePosition": in_line, "slow": tried_again or late,
            "etaSeconds": _rounded_eta(queue.get("queueEtaSeconds")) if in_line else usual if fits else None}


# ---------------------------------------------------------------------------
# Money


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
            notify=False, **values):
    headline, body, label = _copy(case, **values)
    body = _with_email_clause(case, body, notify)
    return dict(stage=stage, state=state, headline=headline, body=body, holdingReason=holding,
                action=_action(action, label, url) if action else None,
                next=_next(next_kind, label, run_id=run_id, url=url if next_kind == "view_article" else None)
                if next_kind and label else None,
                runId=run_id)


# ---------------------------------------------------------------------------
# The projection


def _audience_known(organization, config, facts) -> bool:
    from .content_first_article import audience_for
    return audience_for(organization, config, facts) is not None


def project_founder_journey(organization, *, user, company, now=None, run_id=None, include_setup=False,
                            onboarding=False, passive=False, include_directory=False) -> dict:
    """The IF-P1-03 journey body for this company, with its ``etag``.

    ``onboarding`` (the client sent ``?onboarding=3``) adds the v3 onboarding
    block and the ``confirm_profile`` ask while ``MY_STARTUP_ONBOARDING_V3_ENABLED``
    is on; otherwise the body is unchanged. With ``include_setup`` (the client
    sent ``?setup=1``) it carries the E6 ``setup`` state.
    """
    from founder_articles import publishing, runs as saved_articles, unwritten
    from website_adapter import shown_home

    from . import founder_journey_p2 as p2, startup_onboarding
    from .activation import first_article_capability
    from .first_article_entitlement import entitlement_state
    company_id = str(getattr(company, "pk", "") or "")
    if organization is None:
        # Pre-organisation records have no stored work. A passive read must
        # never create a tenant, even on released clients that omit dashboard=1.
        from .founder_journey_contract import enrich_journey, validate_journey
        from .founder_setup_state import decide_setup
        payload = {
            "version": VERSION, "companyId": company_id, "cohort": cohorts.NEW_JOURNEY,
            **_decide("website", None, "website", next_kind="add_website"),
            "etaSeconds": None, "queuePosition": None, "draftReadyNotifications": False,
            "switchTopicAvailable": False, "githubReturn": None,
            "website": {"hasWebsite": False, "domain": None, "platform": None, "blogUrl": None,
                        "publishAutomatically": "unavailable"},
            "firstArticle": first_article_capability(entitlement_state(None, user)),
            "pollAfterMs": POLL_AFTER_MS[None], "supportCode": None, "emailable": False,
        }
        if include_setup:
            payload["setup"] = decide_setup({"github": "no_website"})
        payload = enrich_journey(payload, organization=None, company=company, config=None, user=user,
                                 run=None, article=None)
        return validate_journey(_with_etag(payload))
    config = cohorts._config_for(organization) or cohorts._EmptyConfig
    now = now or timezone.now()
    role = (p2.optional("founder_tools.startup_team", "viewer_role", user, organization)
            if getattr(settings, "MY_STARTUP_TEAM_ENABLED", False) else None)
    marker = cohorts.read_marker(organization, config) or {}
    first_article = first_article_capability(entitlement_state(organization, user, config=config, now=now))
    notify = draft_ready_notifications(organization, user)
    from founder_tools.profile_fields import PROFILE_KEY
    from founder_tools.website_address import parse
    from rest_framework.exceptions import ValidationError

    domain = organization.domain if cohorts.organization_has_website(organization) else None
    strategy = getattr(config, "pillar_strategy", None)
    details = strategy.get(PROFILE_KEY) if isinstance(strategy, dict) else None
    if isinstance(details, dict) and "publicUrl" in details:
        try:
            domain = parse(details["publicUrl"]).host if details.get("publicUrl") else None
        except (ValueError, ValidationError):
            domain = None
    has_website = bool(domain)
    connection = _connection(organization)
    site = _site_profile(config)
    run = latest_article_run(organization) if run_id is None else _asked_for(organization, run_id)
    run, article = saved_articles.shown(run, someone_waits=run_id is not None and not passive)
    facts = {"etaSeconds": None, "queuePosition": None, "switchTopicAvailable": False}
    points = unwritten.points(run) if run is not None and article is None and unwritten.over(run) else None
    # The page of one article is about that article alone.
    website = (_on_home(organization, user, may=role != "member", began=connection is not None or run is not None)
               if run_id is None else shown_home.OnHome())

    # An article says itself how it stands.
    decision = _published_article(run, article)
    if decision is None and article is not None:
        decision = p2.line("ask_review_draft", run=run)
    if decision is None and points is not None:
        decision = unwritten.last_word(run)
    if decision is None and run is not None and run.status in ACTIVE_STATUSES:
        decision = _writing_decision(run, facts, organization=organization, user=user, company=company, config=config,
                                     first_article=first_article, notify=notify, now=now)

    over = run_id is None and decision is not None and _makes_way(decision, run, website, now)
    if over:
        decision = run = article = points = None
    elif points is not None and (first := _before_another(website, config, decision)):
        decision, run, points = first, None, None
    elif decision is not None:
        decision = _beside(website, decision)
    if decision is None and getattr(connection, "state", None) == "revoked":
        decision = {**p2.line("ask_authorize_github_revoked"), "body": website.card.body if website.card else None}
    if decision is None and role == "owner" and p2.optional("founder_tools.startup_team", "pending_request_count",
                                                            organization, default=0):
        decision = p2.line("ask_approve_join_request")
    if decision is None and terms_out_of_date(user):
        decision = p2.line("ask_agree_terms")

    onboarding = bool(onboarding and startup_onboarding.enabled())
    unconfirmed = bool(onboarding and startup_onboarding.is_unconfirmed(
        organization, config=config, connection=connection, one_liner=_one_liner(organization)))
    # Members never confirm the owner's details.
    unconfirmed = unconfirmed and _viewer_is_owner(user, organization)
    if decision is None and unconfirmed:
        decision = _decide("website", "your_turn", "confirm_profile", action="confirm_profile",
                           url=f"/my-startup/start?company_id={company_id}")

    if decision is None:
        decision = _owner_request_decision(organization=organization, company=company, config=config,
                                           user=user, now=now)

    if decision is None and website.card and (over or not website.meanwhile):
        decision = _about_the_website(website.card)
        run = article = points = None                       # The apps refuse an article that the card doesn't speak of.

    if decision is None and run is None:
        live_url = _https_or_none(getattr(_live_article(organization), "live_url", None))
        if live_url:
            decision = (_about_the_website(website.card) if website.card else
                        _beside(website, _decide("done", "done", "done_live", next_kind="view_article", url=live_url)))

    if decision is None and not has_website and not _one_liner(organization):
        decision = _decide("website", None, "website", next_kind="add_website")

    if decision is None and run is None:
        from .content_first_article import website_gate_open
        if not website_gate_open(organization):
            # GitHub-first onboarding: the website comes before any article is written.
            decision = _decide("website", None, "connect_github", next_kind="add_website")

    if decision is None:
        decision = _beside(website, _first_article_decision(organization=organization, company=company, config=config,
                                                            user=user, first_article=first_article), before=True)

    if run_id is not None:
        if is_owner_initiated_stop(run):
            decision = unwritten.after_their_stop(run, decision)
        else:
            decision["runId"] = run_id
    if article is not None:
        # It is read, changed and published on its own page.
        for step in filter(None, (decision["action"], decision["next"])):
            if (step.get("id") or step.get("kind")) in {"review_draft", "view_draft"}:
                step["url"] = saved_articles.address(article, company_id)
    payload = {
        "version": VERSION, "companyId": company_id, "cohort": cohorts.NEW_JOURNEY,
        "stage": decision["stage"], "state": decision["state"], "headline": decision["headline"],
        "body": decision["body"], "holdingReason": decision.get("holdingReason"), "action": decision["action"],
        "next": decision["next"], "runId": decision["runId"], "etaSeconds": facts["etaSeconds"],
        "queuePosition": facts["queuePosition"], "draftReadyNotifications": notify,
        "switchTopicAvailable": facts["switchTopicAvailable"], "githubReturn": _github_return(marker, now),
        "website": {
            "hasWebsite": has_website,
            "domain": domain,
            "platform": str(site.get("platform") or "") or None,
            "blogUrl": _https_or_none(site.get("blogUrl")),
            # Publishing is a press on the article's own page. Released apps still ask for this word.
            "publishAutomatically": "available" if has_website else "unavailable",
        },
        "firstArticle": first_article,
        "pollAfterMs": _poll_after(decision),
        "supportCode": None,
    }
    payload["emailable"] = p2.emailable(organization, user)
    if decision.get("copyId"):
        payload["copyId"] = decision["copyId"]
    if article is not None and (count := publishing.marked_places(article)):
        payload["claims"] = {"count": count}
    if points is not None:
        payload["pointsOutcome"] = points
    if getattr(settings, "MY_STARTUP_TEAM_ENABLED", False):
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
    if getattr(user, "is_staff", False) and getattr(settings, "MY_STARTUP_STAFF_CONSOLE_ENABLED", False):
        payload["staffConsole"] = True
    if include_setup:
        from .founder_setup_state import setup_state
        payload["setup"] = setup_state(organization, config=config, connection=connection)
    if onboarding:
        payload["onboarding"] = startup_onboarding.block(organization, config=config, user=user,
                                                         has_website=has_website, unconfirmed=unconfirmed)
    action_id = (payload["action"] or {}).get("id")
    logger.info("founder_journey_projection org=%s stage=%s state=%s action=%s", organization.pk,
                payload["stage"], payload["state"], action_id or "")
    from .founder_journey_contract import enrich_journey, validate_journey
    payload = enrich_journey(payload, organization=organization, company=company, config=config, user=user, run=run,
                             article=article)
    # Keep signed pages, reviewer credentials and commands off the shared dashboard poll.
    # The optional summary participates in the ETag just like the onboarding projection.
    if include_directory:
        from website_adapter.directory import summary_for
        directory = summary_for(organization, user=user, company=company)
        if directory is not None:
            payload["directory"] = directory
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
    if decision.get("settling"):
        # The article is over, but its points are still on their way back. That is what its founder waits for.
        return POLL_AFTER_MS["working"]
    return POLL_AFTER_MS.get(decision["state"], POLL_AFTER_MS[None])


def _viewer_is_owner(user, organization) -> bool:
    from founder_tools.services import organization_owner_user_id
    return bool(getattr(user, "pk", None)) and organization_owner_user_id(organization) == user.pk


def _one_liner(organization) -> str:
    from startup_updates.models import StartupProfile
    profile = StartupProfile.objects.filter(organization_id=organization.pk).only("short_description").first()
    return str(getattr(profile, "short_description", "") or "").strip()


def _on_home(organization, user, *, may, began):
    """What Home says about their website. Home itself never fails for it."""
    from website_adapter import shown_home
    try:
        return shown_home.read(organization, user, may=may, began=began)
    except Exception:
        logger.exception("founder_journey_website_unavailable org=%s", organization.pk)
        return shown_home.OnHome()


def _makes_way(decision, run, website, now) -> bool:
    """Whether an article gives up the card. One that is online does for a website that has something to say. One that couldn't be
    written does after a day, once its points are settled, unless its founder can try again while we are at work on the website."""
    from founder_articles import unwritten
    if decision["stage"] != "done":
        return False
    if decision["state"] == "done":
        return website.card is not None
    return not website.meanwhile and not decision.get("settling") and now - unwritten.ended_at(run) > UNWRITTEN_FOR


def _before_another(website, config, decision):
    """The card of an article that couldn't be written, when no other one can be before their website is connected: what
    became of it, and the way to the website in place of another try. None when they can try again."""
    from .content_first_article import website_first
    first = website_first(config) if website.card and not decision.get("settling") else None
    return first and _about_the_website(website.card._replace(
        headline=decision["headline"], body=f"{decision['body']} {first['words']}", button=first["button"]))


def _beside(website, decision, *, before=False) -> dict:
    """The card with one sentence about the website, unless it says already what stops that."""
    body = decision["body"] or ""
    if not website.beside or website.reason and website.reason in body:
        return decision
    return {**decision, "body": " ".join(filter(None, (website.beside, body) if before else (body, website.beside)))}


def _about_the_website(card) -> dict:
    """The website's own card. Its button opens the website's page, in every app that is out there. Without one it only says
    what goes on."""
    return {"stage": "setup", "state": "your_turn" if card.button else "working", "headline": card.headline, "body": card.body,
            "holdingReason": None, "action": _action("authorize_github", card.button) if card.button else None, "next": None,
            "runId": None}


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
    status = owner_requests.wait_status(config, now=now, user=user, company_id=getattr(company, "pk", None))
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


def _live_article(organization):
    from .models import ArticlePublishStatus
    from .article_placements import shown_articles
    return (shown_articles(organization).filter(publish_status=ArticlePublishStatus.LIVE, live_url__isnull=False)
            .exclude(live_url="").order_by("-live_verified_at", "-published_at").first())


def _writing_decision(run, facts, *, organization, user, company, config, first_article, notify, now):
    """What a founder hears while an article is written. ``facts`` takes the numbers that go beside it."""
    from founder_articles import progress

    doing = progress.doing(run)
    writing = writing_facts(run, doing, now=now)
    facts["etaSeconds"], facts["queuePosition"] = writing["etaSeconds"], writing["queuePosition"]
    facts["switchTopicAvailable"] = bool(
        writing["slow"] and first_article["attemptsUsed"] < first_article["attemptsAllowed"]
        and switch_topic_admissible(organization, user=user, company=company, run=run, config=config, now=now))
    timed = "" if writing["etaSeconds"] else "_no_eta"
    case = ("article_waiting" if writing["queuePosition"] else f"article_starting{timed}" if not doing
            else "article_writing_slow" if writing["slow"] else f"article_writing{timed}")
    return _decide("writing", "working", case, next_kind="view_progress", run_id=run.run_id, notify=notify,
                   ordinal=ordinal(writing["queuePosition"] or 1), minutes=minutes(writing["etaSeconds"] or 0), doing=doing)


def _published_article(run, article):
    """How far an article is that the founder published from its own page. None for every other run."""
    from founder_articles.website import progress_of

    found = progress_of(article) if article is not None else None
    if not found:
        return None
    if found["state"] == "changed":
        return _decide("review", "your_turn", "private_edits", action="review_draft", run_id=run.run_id)
    if found["state"] == "live":
        url = _https_or_none(found["link"])
        return _decide("done", "done", "done_live", next_kind="view_article" if url else "view_draft", run_id=run.run_id, url=url)
    if found["state"] == "publishing":
        return _decide("publishing", "working", "publishing_article", next_kind="view_draft", run_id=run.run_id)
    asks = found["state"] in ("needs_you", "not_there")
    theirs = {"action": "review_draft"} if asks else {"next_kind": "view_draft"}
    stopped = _decide("publishing", "your_turn" if asks else "working", "publishing_stopped", run_id=run.run_id, **theirs)
    # It may have been there before somebody took it out of the website's code.
    headline = {"headline": "Your article isn't online"} if found["state"] == "not_there" else {}
    return {**stopped, **headline, "body": found["words"]}


def _first_article_decision(*, organization, company, config, user, first_article):
    """Rules 11 and 12: the first-article stage."""
    from .content_first_article import first_topic, profile_facts
    from .founder_journey_p2 import line
    facts = profile_facts(company, organization, config)
    if not _audience_known(organization, config, facts):
        return line("ask_describe_customer")
    if first_article.get("limit") == "daily_cap":
        return _decide("first_article", None, "daily_cap", holding="busy_today")
    if first_article.get("free"):
        topic = first_topic(organization=organization, company=company, config=config, facts=facts)
        if topic:
            return _decide("first_article", None, "first_free_topic", next_kind="write_first_article",
                           topic=topic["title"])
        return _decide("first_article", None, "first_free", next_kind="write_first_article")
    price, balance = article_price_and_balance(organization, user)
    # This balance belongs to the viewer. When another account is selected,
    # let the review check company affordability instead of asking this
    # person to top up or revealing the other account's shortfall.
    if balance >= price or getattr(organization, "billing_user_id", None) not in (None, user.pk):
        return _decide("first_article", None, "first_paid", next_kind="write_article", price=price)
    return {**_decide("first_article", "your_turn", "buy_points", action="buy_points", price=price, balance=balance,
                      shortfall=max(1, price - balance)), "copyId": "ask_buy_points"}
