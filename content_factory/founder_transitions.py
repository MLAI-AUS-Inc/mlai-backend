"""Durable per-recipient founder transitions, reminders and ask escalation for every startup.

Plan E7: every founder ask is told at 0 h and reminded at 24 and 72 h while
``MY_STARTUP_TURN_REMINDERS_ENABLED`` is on, stops when the ask clears, and is
deduplicated through the callback ledger and the private outbox, so a redeploy
or a fresh process never sends a rung twice.
An ask that waits past its per-action threshold (:data:`ASK_STAFF_THRESHOLDS`)
raises one staff alert (``ask_waiting``), resolved when the ask clears.
``MY_STARTUP_TRANSITION_NOTIFICATIONS_ENABLED`` switches the whole module.
"""
from __future__ import annotations

from copy import deepcopy
from datetime import timedelta
import hashlib
import logging
import time

from django.conf import settings
from django.core.cache import cache
from django.contrib.auth import get_user_model
from django.db import transaction
from django.db.models import Exists, OuterRef, Q
from django.utils import timezone
from django.utils.dateparse import parse_datetime

from system_email.layouts import render_transactional_email

from . import founder_journey_p2 as projection, p2_foundation
from .models import ContentFactoryCallbackEvent, OrganizationContentConfig

logger = logging.getLogger(__name__)
EVENT_TYPE = "founder_transition"
LEASE = timedelta(minutes=10)
RETRY_WINDOW = timedelta(hours=23)
OWNER_ASKS = {"approve_setup", "authorize_github", "approve_join_request", "agree_terms", "describe_customer",
              "choose_articles_page", "send_pr_to_reviewer"}
REMINDER_HOURS = (24, 72)
# First-run cap (D14). An ask that was already waiting before this module
# first saw it, or a reminder rung that was due long before reminders were
# switched on, is backlog: per sweep at most this many such items are queued,
# and the rest wait for a later sweep. Backlog asks get one follow-up only.
FIRST_RUN_SEND_CAP = 10
# Plan E13: a pending GitHub organisation-owner request is one item per startup.
OWNER_REQUEST_ITEM = "github-owner:"
OWNER_REQUEST_ASKS = {"waiting_github_owner_approval", "choose_repository"}
# Plan E7: hours an ask may wait before staff get one alert. A slow merge,
# setup review or GitHub permission is normal, so those wait longer.
STAFF_THRESHOLD_HOURS = 72
ASK_STAFF_THRESHOLDS = {"approve_on_github": 120, "approve_setup": 120, "authorize_github": 120,
                        "waiting_github_owner_approval": 72, "choose_repository": 72}
STAFF_ALERT_REASON = "ask_waiting"
# Plan F7: an optional choice is not a stuck founder. Picking a daily research
# topic belongs in the weekly funnel report, not the staff alert stream.
UNESCALATED_ASKS = frozenset({"choose_research_topic"})
STALE_ASK = timedelta(hours=24)
CATCH_UP_GRACE = timedelta(hours=12)
mapping = projection.mapping


class NoticeFenced(RuntimeError):
    """A lost/expired delivery claim has no authority to send or checkpoint."""


def _assert_claim(row):
    if (row.claimed_at is None or timezone.now() - row.claimed_at >= LEASE
            or not ContentFactoryCallbackEvent.objects.filter(pk=row.pk, claimed_at=row.claimed_at, processed_at__isnull=True).exists()):
        raise NoticeFenced()


def owns_notifications(organization):
    """True while this module owns the startup's transition sends: every startup's (plan E7, D14, D15).

    The goal notifier stands down for them, so the two never both send
    (``website_notification_outbox.enabled``).
    """
    return bool(getattr(settings, "MY_STARTUP_TRANSITION_NOTIFICATIONS_ENABLED", False)
                and organization is not None and getattr(organization, "pk", None) is not None)


def escalates_asks(organization):
    """True while this module raises the per-action staff alerts for the startup's asks."""
    return bool(owns_notifications(organization) and getattr(settings, "ARTICLES_FOUNDER_JOURNEY_ALERTS_ENABLED", False))


def tracks_item(organization_id, item, now=None):
    """Whether the ladder's staff alert covers ``item``'s current ask (it replaces the generic one).

    True only while the ladder last saw the item as a founder ask and either
    already raised its own alert or is still inside that ask's threshold
    (plus a sweep's grace). An item the ladder stopped following (older than
    its run window, or recorded as done) falls back to the generic detector,
    so a stuck founder is never left without any staff alert.
    """
    strategy = OrganizationContentConfig.objects.filter(organization_id=organization_id).values_list(
        "pillar_strategy", flat=True).first()
    record = mapping(mapping(mapping(mapping(strategy).get("founder_notices")).get("last")).get(item))
    if record.get("state") != "your_turn" or not record.get("ask"):
        return False
    if record.get("escalated"):
        return True
    since = _moment(record.get("at"))
    now = now or timezone.now()
    return since is not None and now - since < timedelta(hours=staff_threshold(record.get("ask"))) + CATCH_UP_GRACE


def _owner(organization):
    from founder_tools.services import organization_owner_user_id
    return organization_owner_user_id(organization)


def resolve_recipients(organization, *, item, ask=None):
    """Fresh, active recipients; owner-only asks never inherit a broad team list.

    An owner-request ask (plan E13) goes only to the founder who asked the
    GitHub owner, while they are still a current recipient.
    """
    if ask in OWNER_REQUEST_ASKS:
        status = _owner_request_status(organization)
        requester = (status or {}).get("user_id")
        return [user for user in _resolve_recipients(organization, item=item, ask=None) if user.pk == requester]
    return _resolve_recipients(organization, item=item, ask=ask)


def _owner_request_status(organization, now=None):
    from integrations.services import github_owner_requests as owner_requests
    config = OrganizationContentConfig.objects.filter(organization=organization).first()
    return owner_requests.wait_status(config, now=now) if config is not None else None


def _resolve_recipients(organization, *, item, ask=None):
    from founder_tools.membership import active_memberships, shared_workspace

    workspace = shared_workspace(organization)
    if workspace:
        return list(get_user_model().objects.filter(
            pk__in=active_memberships(workspace).values("user_id"),
        ).order_by("pk"))
    owner_id = _owner(organization)
    candidates = projection.optional("founder_tools.startup_team", "notification_recipients",
        organization, item=item, ask=ask)
    if candidates is None:
        candidates = get_user_model().objects.filter(pk=owner_id, is_active=True)
    ids = {getattr(user, "pk", None) for user in candidates}
    owner_only = ask in OWNER_ASKS or (ask == "approve_on_github" and not item.startswith("article:"))
    if ask == "approve_on_github" and item.startswith("article:"):
        from workflow_runs.models import ContentFactoryRun
        run = ContentFactoryRun.objects.filter(run_id=item.split(":", 1)[1], organization=organization).first()
        if (run is None or run.workflow not in {"article_generation", "article_revision", "direct_generate", "confirmed_topic", "content_factory_article"}
                or mapping(mapping(run.result).get("publish_pr_v1")).get("kind") in {"setup", "scaffold", "proxy"}):
            owner_only = True
    if owner_only:
        ids &= {owner_id}
    users = get_user_model().objects.filter(pk__in=ids, is_active=True).order_by("pk")
    allowed = []
    for user in users:
        if user.pk == owner_id:
            allowed.append(user)
            continue
        if not getattr(settings, "MY_STARTUP_TEAM_ENABLED", False):
            continue
        if projection.optional("founder_tools.startup_team", "viewer_role", user, organization) != "member":
            continue
        if ask == "approve_on_github" and not projection.optional("founder_tools.startup_team", "member_may_publish", user, organization, default=False):
            continue
        allowed.append(user)
    return allowed


def logical_key(organization_id, item, event, state, user_id, channel):
    """The contract identity contains only server-owned identifiers and enum values."""
    return f"founder-transition:{organization_id}:{item}:{event}:{state}:{user_id}:{channel}"


def bounded_key(value, maximum):
    """Preserve exact keys when they fit; hash only the representation overflow."""
    return value if len(value) <= maximum else "founder-transition:" + hashlib.sha256(value.encode()).hexdigest()


def _moment(value):
    try:
        parsed = parse_datetime(value) if isinstance(value, str) else None
        return parsed if parsed and not timezone.is_naive(parsed) else None
    except ValueError:
        return None


def _company(organization):
    from founder_tools.models import VibeRaisingCompany
    return VibeRaisingCompany.objects.filter(organization=organization).order_by("created_at").first()


def _copy(event, state, organization):
    ask = state.get("ask")
    run = state.get("run")
    result = mapping(getattr(run, "result", None))
    title = str(result.get("article_title") or mapping(run.run_request if run else {}).get("title") or "Your article")[:180]
    host = str(organization.domain or "your website")[:200]
    if event.startswith("your_turn"):
        count = projection.claims_count(run) if run else None
        rows = {
            "choose_research_topic": ("Your article topics are ready", "Choose one of your saved topics to start an article.", "Choose a topic"),
            "approve_setup": ("Your blog page is ready", "Take a look, then add it to your website.", "Add to my website"),
            "approve_on_github": ("GitHub needs your approval", "Approve one change on GitHub for your blog.", "Approve on GitHub"),
            "authorize_github": ("MLAI needs access to your website on GitHub", "Give MLAI access on GitHub so we can keep going.", "Give access on GitHub"),
            "review_draft": ("Please check your draft", f"Your draft is ready. Please check the {count} highlighted sentences before you use it." if count else "Your draft is ready. Please check it before you use it.", "Check them" if count else "Read your article"),
            "describe_customer": ("Tell us about your customer", "One short answer and we'll start your article.", "Describe your customer"),
            "agree_terms": ("Please agree to our updated terms", "Our terms were just updated. Please tick to agree again.", "Agree to the terms"),
            "approve_join_request": ("Someone asked to join your team", "Review the request in MLAI.", "Review request"),
            "choose_articles_page": ("Choose your articles page", "We found more than one page that could hold your articles. Pick the one to use.", "Choose a page"),
            "waiting_github_owner_approval": ("Your GitHub owner hasn't approved MLAI yet",
                "Send your GitHub organisation owner the approval link from MLAI, or invite your developer to your team to do it.",
                "Get the link"),
            "choose_repository": ("Choose your website's repository", "Pick the GitHub repository that holds your website so we can keep going.",
                "Choose your repository"),
            "send_pr_to_reviewer": ("Your change needs a reviewer on GitHub", "Send the pull request to the person who reviews changes to your website.", "Get the link"),
        }
        if ask == "buy_points":
            from .founder_journey import article_price_and_balance
            owner = get_user_model().objects.filter(pk=_owner(organization)).first()
            cost, balance = article_price_and_balance(organization, owner)
            missing = max(1, cost - balance)
            value = (f"You need {missing} more points", f"This article uses {cost} points. You have {balance}.", f"Get {missing} more points")
        else:
            value = rows.get(ask)
        if value and event != "your_turn":value = ("Reminder: " + value[0], value[1], value[2])
        return value
    if event == "blog_live":return "Your blog page is live", f"New articles can now go live on {host}.", "View your blog"
    if event == "article_live":return "Your article is live!", f"{title} is now on {host}.", "View article"
    if event == "research_ready":return "Your research is ready", "Choose a topic for your next article.", "View your articles"
    if event == "article_stopped":
        from founder_articles import unwritten
        if unwritten.over(run):
            # In the chat these words stand alone, without the subject.
            body = f"We couldn't write {unwritten.name_of(run)}. {unwritten.last_word(run)['body']}"
        else:
            body = projection.line("stopped", run=run, outcome=projection.article_outcome(run))["body"]
        return "We couldn't write this one", body, "Open your startup"
    return {
        "ladder_exhausted": ("Your website's checks didn't accept the blog page", "Your articles are still ready to copy.", "Open your startup"),
        "staff_fixing_update": ("We're still fixing your blog setup", "This one is on us and nothing is needed from you. "
            "Within a week of it stopping you'll have a working blog page or a straight answer.", "Open your startup"),
        "staff_fixing_cant_be_done": ("We couldn't set up your blog yet", "We couldn't make your website work with MLAI "
            "articles yet. Check your points activity for any refund. We'll let you know when we can help.", "Open your startup"),
        "team_resolved": ("All sorted", "We fixed the problem and picked up where we left off.", "Open your startup"),
        "join_approved": ("You're on the team", "You're on the team for " + str(organization.name)[:120] + ".", "Open your startup"),
        "member_joined": ("Someone joined your team", str(state.get("first_name") or "Someone")[:100] + " joined " + str(organization.name)[:120] + ".", "Review your team"),
    }.get(event)


def _notice_extras(config, event, ask, state, link):
    """The topic cards or article screenshot a notice carries (topic_choice_message).

    Topic notices list the three topics with their search trends, each linking
    to the same choice page with that topic picked. Draft notices carry the
    preview screenshot of the generated article. Both are saved with the
    notice, so a retry sends exactly what the first attempt rendered.
    """
    from .topic_choice_message import TOPIC_LIMIT, article_screenshot_url, card_from_topic
    extras = {}
    try:
        if ask == "choose_research_topic" or (event == "research_ready" and state.get("topic_choices")):
            from urllib.parse import quote
            from .discovery_handoff import pending_selection
            selection = pending_selection(config)
            if selection and (not state.get("run_id") or selection[0].run_id == state.get("run_id")):
                topics = []
                for index, choice in enumerate(selection[1][:TOPIC_LIMIT]):
                    pick = link + ("&" if "?" in link else "?") + "topic=" + quote(str(choice.get("id") or ""), safe="")
                    card = card_from_topic(choice, rank=index + 1, pick_url=pick)
                    topics.append({"rank": card.rank, "title": card.title, "keyword": card.keyword,
                                   "pick_url": card.pick_url, "volume_label": card.volume_label,
                                   "trend_status": card.trend_status, "trend_percent": card.trend_percent,
                                   "trend_period": card.trend_period, "trend_source": card.trend_source,
                                   "history": list(card.history), "history_labels": list(card.history_labels),
                                   "difficulty": card.difficulty, "why": card.why, "chart_url": card.chart_url})
                if topics:
                    extras["topics"] = topics
        elif ask in {"review_draft", "approve_setup"} and state.get("run") is not None:
            screenshot = article_screenshot_url(getattr(state["run"], "result", None))
            if screenshot:
                extras["screenshot"] = screenshot
    except Exception:  # A missing extra must never stop the notice itself.
        logger.warning("founder_notice_extras_failed org=%s event=%s", config.organization_id, event, exc_info=True)
    return extras


def _reserve(config, item, event, state, *, now, only_user=None):
    """Reserve metadata and ledger rows in the caller's organization transaction."""
    organization = config.organization
    company = _company(organization)
    copy = state.get("said") or _copy(event, state, organization)
    if not company or not copy:
        return 0
    ask = state.get("ask")
    recipients = resolve_recipients(organization, item=item, ask=ask)
    from founder_tools.membership import has_membership, shared_workspace

    workspace = shared_workspace(organization)
    if not workspace and event in {"ladder_exhausted", "member_joined"}:
        recipients = [user for user in recipients if user.pk == _owner(organization)]
    if only_user is not None:
        if event == "join_approved" and workspace and has_membership(only_user, workspace):
            recipients = [only_user]
        elif event == "join_approved" and projection.optional("founder_tools.startup_team", "viewer_role", only_user, organization) == "member":
            recipients = [only_user] if only_user.is_active else []
        else:
            recipients = [user for user in recipients if user.pk == only_user.pk]
    link = state.get("link") or projection.destination(organization, company.pk, run_id=state.get("run_id"), ask=ask, item=item)
    if event == "research_ready" and state.get("topic_choices"):
        link = projection.destination(organization, company.pk, run_id=state["run_id"], ask="choose_research_topic")
    elif link and event == "research_ready":
        from urllib.parse import urlsplit, urlunsplit
        target = urlsplit(link)
        link = urlunsplit((target.scheme, target.netloc, "/my-startup/articles", target.query, ""))
    if not link:
        return 0
    extras = _notice_extras(config, event, ask, state, link)
    strategy = deepcopy(mapping(config.pillar_strategy))
    notices = strategy.setdefault("founder_notices", {"version": 1, "last": {}})
    outbox = notices.setdefault("outbox", {})
    created = 0
    for user in recipients:
        channels = ("email", "dm")
        for channel in channels:
            full = logical_key(organization.pk, item, event, ask or state["state"], user.pk, channel)
            identifier = bounded_key(full, 100)
            if identifier in outbox:continue
            _, added = ContentFactoryCallbackEvent.objects.get_or_create(event_id=identifier, defaults={
                "job_id": str(organization.pk), "event_type": EVENT_TYPE, "emitted_at": now})
            if identifier not in outbox:
                outbox[identifier] = {"key": full, "item": item, "event": event, "state": state["state"], "ask": ask,
                    "user_id": user.pk, "channel": channel, "run_id": state.get("run_id"),
                    "subject": copy[0], "body": copy[1], "button": copy[2], "link": link,
                    "at": now.isoformat(), "next_at": now.isoformat(), **extras}
            created += int(added)
    OrganizationContentConfig.objects.filter(pk=config.pk).update(pillar_strategy=strategy)
    config.pillar_strategy = strategy
    return created


SETUP_WORKFLOWS = frozenset({"article_system_setup", "hosted_native_verification"})


def item_state(organization, run, *, config, now):
    """A notification item reads durable state, without the full dashboard queries.

    None for a run nobody is written to about: P2 did not apply to its startup
    when it was started (``p2_foundation.stamped``).
    """
    from founder_articles import unwritten
    from founder_articles.runs import article_of, marked
    if marked(run):
        # founder_notification_outbox says once that the article can be opened. Reading it is no task to remind about.
        done, copy_id = run.status == "completed" or article_of(run) is not None, None
        if not done and unwritten.over(run) and unwritten.points(run)["state"] != "pending":
            done, copy_id = True, "stopped"
        return {"state": "done" if done else "working", "ask": None, "copyId": copy_id, "run_id": run.run_id, "run": run}
    if not p2_foundation.stamped(run):
        return None
    decision = projection.run_decision(organization, run, config=config, user=None, now=now)
    receipt = mapping(mapping(run.result).get("publish_pr_v1"))
    if (run.workflow in {"article_system_setup", "hosted_native_verification"}
            and not mapping(run.result).get("merge_v1") and receipt.get("kind") in {"setup", "scaffold", "proxy"}):
        approval = mapping(mapping(run.result).get("owner_merge_approval_v1"))
        if not approval or mapping(mapping(mapping(run.result).get("self_heal_v1")).get("merge_worker")).get("manual"):
            decision = {"state": "your_turn", "action": {"id": "approve_on_github" if approval else "approve_setup"}}
    if decision is None:
        if run.status in {"completed", "awaiting_approval", "approval_required"} and run.approval_state != "approved":
            decision = {"state": "your_turn", "action": {"id": "review_draft"}}
        else:
            decision = {"state": "working", "action": None}
    ask = _reviewer_ask(mapping(decision.get("action")).get("id"), getattr(config, "website_connection", None), run)
    if ask == "review_draft" and run.workflow in SETUP_WORKFLOWS:
        # A blog-page setup awaiting the founder is not an article draft: never
        # tell them "Your draft is ready. Read your article" for it.
        ask = "approve_setup"
    if ask == "review_draft":
        from website_adapter import on_new_path
        if on_new_path(getattr(config, "website_connection", None)):
            # Drafts from before have pages of their own there (founder_articles.older). This is an earlier version of one.
            return {"state": "done", "ask": None, "copyId": None, "run_id": run.run_id, "run": run}
    return {"state": decision["state"], "ask": ask,
        "copyId": decision.get("copyId"), "run_id": run.run_id, "run": run}


def _reviewer_ask(ask, connection, run=None):
    """Plan E8: remind about the reviewer step when the founder cannot merge alone."""
    if ask != "approve_on_github":
        return ask
    from .website_repository_selection import REVIEWER_ACTION, reviewer_needed
    return REVIEWER_ACTION if reviewer_needed(connection, run) else ask


def website_item_state(config, *, now, setup_run=None):
    """Current website asks/live proof, including goals with no CF run yet."""
    from . import founder_journey_cohort as cohorts, registry_policy
    from .website_goal_notifications import notice_for
    from .website_models import WebsiteConnectionOperation
    organization = config.organization
    connection = getattr(config, "website_connection", None)
    if connection and connection.organization_id == organization.pk:
        if connection.state == "revoked":
            return {"state": "your_turn", "ask": "authorize_github", "run_id": None,
                "since": getattr(connection, "updated_at", None)}
        from website_adapter import on_new_path
        if on_new_path(connection):
            return {"state": "done", "ask": None, "run_id": None}       # website_adapter.tell says the rest.
        operation = WebsiteConnectionOperation.objects.filter(connection=connection, generation=connection.generation,
            action="prepare").order_by("-created_at", "-pk").first()
        notice = notice_for(operation, now=now) if operation else None
        if notice and notice["state"] == "needs_you":
            ask = registry_policy.canonical_action_id(notice.get("action"))
            if ask is None and notice.get("action") == "choose_articles_page":
                # Asked only under the founder's recorded "I choose" consent (plan A9).
                from .founder_journey import PAGE_CHOICE_ACTION, _page_policy, retired_actions
                if PAGE_CHOICE_ACTION not in retired_actions(page_policy=_page_policy(operation.receipt)):
                    ask = PAGE_CHOICE_ACTION
            if ask in OWNER_ASKS | {"approve_on_github", "review_draft"}:
                return {"state": "your_turn", "ask": _reviewer_ask(ask, connection), "run_id": None, "since": getattr(operation, "updated_at", None)}
        if (notice and notice["state"] == "done") or cohorts.has_connected_website(organization):
            return {"state": "done", "ask": None, "verified_live": True, "run_id": None}
    if setup_run is None:
        if connection is None:
            return None
        from workflow_runs.models import ContentFactoryRun
        setup_run = ContentFactoryRun.objects.filter(organization=organization,
            workflow__in={"article_system_setup", "hosted_native_verification"}).order_by("-created_at", "-pk").first()
    return item_state(organization, setup_run, config=config, now=now) if setup_run else None


def first_run_budget(cap=FIRST_RUN_SEND_CAP):
    """One sweep's allowance of backlog sends (first notices and catch-up reminders)."""
    return {"left": max(0, int(cap)), "deferred": 0}


def _spend_first_run(budget):
    if budget is None:
        return True
    if budget["left"] <= 0:
        budget["deferred"] += 1
        return False
    budget["left"] -= 1
    return True


def _ask_started(state):
    """Best stored evidence of when the ask began, or None when nothing says."""
    for value in (state.get("since"), getattr(state.get("run"), "updated_at", None)):
        if value is not None and not timezone.is_naive(value):
            return value
    return None


def _reminder_queued(config, item, event, ask):
    """Whether this rung was already queued for this item's current ask (a new ask on the item gets its own)."""
    outbox = mapping(mapping(mapping(config.pillar_strategy).get("founder_notices")).get("outbox"))
    return any(mapping(notice).get("item") == item and mapping(notice).get("event") == event
               and mapping(notice).get("ask") == ask for notice in outbox.values())


def observe(config, item, state, *, now, budget=None):
    """CAS-like observation under the organization row lock queues a transition once.

    ``budget`` (from ``first_run_budget``) caps backlog sends for one sweep:
    the first notice of an item that is not provably fresh (an ask already
    older than a day when first seen, or an item with no start evidence), and
    a reminder rung that was due long before it could be sent
    (reminders switched on for old asks). Over the cap the item is left as it
    was, so a later sweep queues it. One observation queues at most one
    reminder, the latest rung due; a backlog ask gets one follow-up only.
    """
    notices = deepcopy(mapping(mapping(config.pillar_strategy).get("founder_notices")))
    last = notices.setdefault("last", {})
    previous = mapping(last.get(item))
    event_kind = "your_turn" if state["state"] == "your_turn" and state.get("ask") else "article_stopped" if state.get("copyId") == "stopped" else "ladder_exhausted" if state.get("copyId") == "done_copy_ready_ladder_exhausted" else None
    if state["state"] == "done" and mapping(mapping(getattr(state.get("run"), "result", None)).get("deploy_v1")).get("url"):
        event_kind = "article_live" if item.startswith("article:") else "blog_live"
    if state.get("verified_live") and item.startswith("website:"):event_kind = "blog_live"
    same = (previous.get("state"), previous.get("ask"), previous.get("event")) == (state["state"], state.get("ask"), event_kind)
    reminders = bool(getattr(settings, "MY_STARTUP_TURN_REMINDERS_ENABLED", False))
    event = None
    if not same and previous.get("escalated"):
        # The ask this alert was about cleared or changed: the alert resolves.
        _resolve_escalation(config, previous["escalated"], now=now)
    if same and state["state"] == "your_turn" and state.get("ask"):
        created_alert = _escalate(config, item, state, previous, now=now)
        if created_alert:
            previous = mapping(mapping(mapping(config.pillar_strategy).get("founder_notices")).get("last")).get(item)
            notices = deepcopy(mapping(mapping(config.pillar_strategy).get("founder_notices")))
            last = notices.setdefault("last", {})
    if not same:
        started = _ask_started(state)
        stale = started is not None and now - started >= STALE_ASK
        backlog = bool(not previous and event_kind == "your_turn" and stale)
        # Any first notice of an item that is not provably fresh (old, or no
        # start evidence at all, e.g. an article that went live weeks ago when
        # notifications are first switched on) spends the sweep's allowance.
        capped = bool(not previous and event_kind and (started is None or stale))
        if capped and not _spend_first_run(budget):
            return 0
        last[item] = {"state": state["state"], "ask": state.get("ask"), "event": event_kind, "at": now.isoformat(),
            **({"backlog": True} if backlog else {})}
        event = event_kind
    if same and not (state["state"] == "your_turn" and reminders):
        return 0
    strategy = {**mapping(config.pillar_strategy), "founder_notices": {**notices, "version": 1}}
    OrganizationContentConfig.objects.filter(pk=config.pk).update(pillar_strategy=strategy)
    config.pillar_strategy = strategy
    created = _reserve(config, item, event, state, now=now) if event and not state.get("already_announced") else 0
    if same and state["state"] == "your_turn" and state.get("ask") and reminders:
        created += _remind(config, item, state, previous, now=now, budget=budget)
    return created


def staff_threshold(ask):
    """Hours ``ask`` may wait before one staff alert (plan E7)."""
    return ASK_STAFF_THRESHOLDS.get(ask, STAFF_THRESHOLD_HOURS)


def escalation_alert_id(config, item, ask, since):
    """The stable staff alert id for one item's ask that began at ``since``."""
    from .founder_journey_alerts import founder_journey_alert_id
    return founder_journey_alert_id(organization_id=config.organization_id, alert_reason=STAFF_ALERT_REASON,
        slot=_escalation_slot(item, ask, since))


def _escalation_slot(item, ask, since):
    return "ask-" + hashlib.sha256(f"{item}|{ask}|{since}".encode()).hexdigest()[:40]


def _escalate(config, item, state, previous, *, now):
    """Queue one staff alert when an ask has waited past its threshold; True when queued now."""
    organization = config.organization
    since = _moment(previous.get("at"))
    if (since is None or previous.get("escalated") or not escalates_asks(organization)
            or state.get("ask") in UNESCALATED_ASKS):
        return False
    hours = staff_threshold(state.get("ask"))
    if now - since < timedelta(hours=hours):
        return False
    from .founder_journey_alerts import queue_founder_journey_alert
    kind = item.split(":", 1)[0]
    details = {"ask": state.get("ask"), "ask_item": {"github-owner": "github_owner"}.get(kind, kind),
               "threshold_hours": hours, "waiting_since_at": since}
    if state.get("run_id"):
        details["item_run_id"] = str(state["run_id"])[:100]
    # Stored before the receipt is queued, so a concurrent sweep that loses
    # the lock race sees it; the alert id is stable, so a repeat is a no-op.
    strategy = deepcopy(mapping(config.pillar_strategy))
    record = mapping(mapping(strategy.setdefault("founder_notices", {}).setdefault("last", {})).get(item))
    alert_id = escalation_alert_id(config, item, state.get("ask"), previous.get("at"))
    strategy["founder_notices"]["last"][item] = {**record, "escalated": alert_id}
    OrganizationContentConfig.objects.filter(pk=config.pk).update(pillar_strategy=strategy)
    queue_founder_journey_alert(organization=organization, alert_reason=STAFF_ALERT_REASON, details=details,
        slot=_escalation_slot(item, state.get("ask"), previous.get("at")))
    # The receipt is written into the same config row: re-read it, so later
    # writes in this observation keep it.
    config.pillar_strategy = OrganizationContentConfig.objects.values_list("pillar_strategy", flat=True).get(pk=config.pk)
    return True


def _resolve_escalation(config, alert_id, *, now):
    from .founder_journey_alerts import resolve_founder_journey_alert
    resolve_founder_journey_alert(config.organization, alert_id, now=now)
    config.pillar_strategy = OrganizationContentConfig.objects.values_list("pillar_strategy", flat=True).get(pk=config.pk)


def owner_request_item_state(config, *, now):
    """The startup's GitHub owner-request ask (plan E13), or None when there is none."""
    from integrations.services import github_owner_requests as owner_requests
    status = owner_requests.wait_status(config, now=now)
    if status is None:
        return None
    return {"state": "your_turn", "ask": status["ask"], "run_id": None, "since": status["since"]}


def _remind(config, item, state, previous, *, now, budget):
    """Queue the latest due reminder rung once; earlier rungs it overtook are skipped."""
    since = _moment(previous.get("at"))
    if not since:
        return 0
    due = [hours for hours in REMINDER_HOURS if now - since >= timedelta(hours=hours)]
    if not due:
        return 0
    followups = previous.get("followups") if type(previous.get("followups")) is int else 0
    if previous.get("backlog") and followups >= 1:
        return 0
    hours = due[-1]
    event = f"your_turn_reminder_{hours}h"
    if _reminder_queued(config, item, event, state.get("ask")):
        return 0
    late = now - since >= timedelta(hours=hours) + CATCH_UP_GRACE
    if late and not _spend_first_run(budget):
        return 0
    created = _reserve(config, item, event, state, now=now)
    strategy = deepcopy(mapping(config.pillar_strategy))
    record = mapping(mapping(strategy.setdefault("founder_notices", {}).setdefault("last", {})).get(item))
    strategy["founder_notices"]["last"][item] = {**record, "followups": followups + 1}
    OrganizationContentConfig.objects.filter(pk=config.pk).update(pillar_strategy=strategy)
    config.pillar_strategy = strategy
    return created


def _current(config, notice, *, now):
    """Re-project a reminder/current ask and re-resolve recipient rights before sends."""
    organization = config.organization
    if not owns_notifications(organization):return None
    user = next((user for user in resolve_recipients(organization, item=notice["item"], ask=notice.get("ask")) if user.pk == notice["user_id"]), None)
    if notice["event"] == "join_approved":
        candidate = get_user_model().objects.filter(pk=notice["user_id"], is_active=True).first()
        user = candidate if projection.optional("founder_tools.startup_team", "viewer_role", candidate, organization) == "member" else None
    if notice["event"] in {"ladder_exhausted", "member_joined"} and notice["user_id"] != _owner(organization):return None
    if user is None:return None
    if notice["event"] == "research_ready":
        from workflow_runs.models import ContentFactoryRun
        from .run_topic_delivery import verified_topic_delivery
        from .run_execution_control import require_current_principal
        run = ContentFactoryRun.objects.filter(run_id=notice.get("run_id"), organization=organization).first()
        if run is None or not str(notice.get("state", "")).startswith("ready:"):
            return None
        try:
            require_current_principal(run)
        except ValueError:
            return None
        if verified_topic_delivery(run, evidence_id=notice["state"][6:], current=True) is None:
            return None
        from urllib.parse import parse_qs, urlsplit
        if parse_qs(urlsplit(notice.get("link", "")).query).get("topic_selection") == ["1"]:
            from .discovery_handoff import pending_discovery
            current = pending_discovery(config)
            if current is None or current.run_id != run.run_id:
                return None
    if notice.get("ask") == "choose_research_topic":
        from .discovery_handoff import may_notify, pending_discovery
        run = pending_discovery(config)
        if notice["event"].startswith("your_turn_reminder_") and not getattr(settings, "MY_STARTUP_TURN_REMINDERS_ENABLED", False):
            return None
        return user if (run is not None and run.run_id == notice.get("run_id")
                        and may_notify(config, run, user, notice.get("channel"))) else None
    if notice["event"] in {"your_turn", "your_turn_reminder_24h", "your_turn_reminder_72h"}:
        from workflow_runs.models import ContentFactoryRun
        if notice["item"].startswith("website:"):
            state = website_item_state(config, now=now)
            return user if state and state.get("state") == "your_turn" and state.get("ask") == notice.get("ask") else None
        if notice["item"].startswith(OWNER_REQUEST_ITEM):
            # Plan E13: stops the moment the owner approves, the website is
            # connected or the request is cleared.
            state = owner_request_item_state(config, now=now)
            return user if state and state.get("ask") == notice.get("ask") else None
        run = ContentFactoryRun.objects.filter(run_id=notice.get("run_id"), organization=organization).first()
        if run is not None:
            from .founder_journey import is_hidden_run
            if run.status in {"cancelled", "denied"} or is_hidden_run(run):return None
            state = item_state(organization, run, config=config, now=now)
            if state is None or state.get("state") != "your_turn" or state.get("ask") != notice.get("ask"):return None
        elif notice.get("ask") == "approve_join_request":
            pending = projection.optional("founder_tools.startup_team", "pending_request_ids", organization, default=[])
            if notice["item"].removeprefix("team:") not in pending:return None
        else:return None
    return user


def _checkpoint(config, row, notice):
    from organizations.models import Organization
    with transaction.atomic():
        Organization.objects.select_for_update().get(pk=config.organization_id)
        current = OrganizationContentConfig.objects.select_for_update().get(pk=config.pk)
        _assert_claim(row)
        strategy = deepcopy(mapping(current.pillar_strategy))
        strategy.setdefault("founder_notices", {}).setdefault("outbox", {})[row.event_id] = deepcopy(notice)
        OrganizationContentConfig.objects.filter(pk=current.pk).update(pillar_strategy=strategy)


def _cards(notice):
    from .topic_choice_message import TopicCard
    cards = []
    for item in notice.get("topics") or []:
        if isinstance(item, dict) and item.get("title"):
            cards.append(TopicCard(
                rank=int(item.get("rank") or len(cards) + 1), title=str(item["title"]), keyword=str(item.get("keyword") or ""),
                pick_url=str(item.get("pick_url") or ""), volume_label=str(item.get("volume_label") or ""),
                trend_status=str(item.get("trend_status") or "unknown"), trend_percent=item.get("trend_percent"),
                trend_period=str(item.get("trend_period") or ""), trend_source=str(item.get("trend_source") or ""),
                history=tuple(item.get("history") or ()), history_labels=tuple(item.get("history_labels") or ()),
                difficulty=item.get("difficulty"), why=str(item.get("why") or ""), chart_url=str(item.get("chart_url") or "")))
    return cards


def _topic_intro(notice):
    return "Here are your top 3 article topics, with how people are searching for them. Pick one and we'll write it."


def _email_payload(notice, address):
    """One frozen Resend request: topic cards or the article screenshot when the notice has them."""
    from .topic_choice_message import render_email_html, render_text, screenshot_email_html
    cards = _cards(notice)
    text = notice["body"] + "\n\n" + notice["button"] + ": " + notice["link"]
    content = ""
    paragraphs = (notice["body"],)
    action = (notice["button"], notice["link"])
    if cards:
        text = render_text(cards, intro=_topic_intro(notice), footer="See all your topics: " + notice["link"])
        content = render_email_html(cards, intro=_topic_intro(notice))
        paragraphs, action = (), ("See all your topics", notice["link"])
    elif notice.get("screenshot"):
        what = "your blog page" if notice.get("ask") == "approve_setup" else "your article"
        content = screenshot_email_html(notice["screenshot"], title=what, link=notice["link"])
    return {
        "from": _sender_address(),
        "to": [address],
        "subject": "Pick your next article" if cards and not notice["subject"].startswith("Reminder") else
                   ("Reminder: Pick your next article" if cards else notice["subject"]),
        "text": text,
        "html": render_transactional_email(
            title="Pick your next article" if cards else notice["subject"],
            preheader="Your top 3 article topics, with search trends." if cards else notice["body"],
            paragraphs=paragraphs,
            content_html=content,
            action_label=action[0],
            action_url=action[1],
        ),
    }


def _chat_text(notice):
    """The MLAI Chat DM body (markdown): topic cards, or the screenshot above the button."""
    from .topic_choice_message import render_text
    cards = _cards(notice)
    if cards:
        return render_text(cards, intro="**Pick your next article.** " + _topic_intro(notice), markdown=True,
                           footer="[See all your topics](" + notice["link"] + ")")
    body = notice["body"]
    if notice.get("screenshot"):
        what = "your blog page" if notice.get("ask") == "approve_setup" else "your article"
        body += "\n\n![Screenshot of " + what + "](" + notice["screenshot"] + ")"
    return body + "\n\n[" + notice["button"] + "](" + notice["link"] + ")"


def _sender_address():
    from .founder_notification_outbox import _sender
    return _sender()


def _deliver(row, config, notice, *, now):
    from . import website_notification_transport as transport
    from .founder_notification_outbox import _devices
    _assert_claim(row)
    user = _current(config, notice, now=now)
    if user is None:return "skipped"
    if notice["channel"] == "email":
        if not projection.verified_email(user):return "skipped"
        if not notice.get("payload"):
            notice["payload"] = _email_payload(notice, user.email)
            _checkpoint(config, row, notice)
        # A changed email may not borrow a frozen message or idempotency key.
        user = _current(config, notice, now=timezone.now())
        if not projection.verified_email(user) or notice["payload"].get("to") != [user.email]:return "skipped"
        _assert_claim(row)
        transport.post_email(notice["payload"], bounded_key(notice["key"], 256), exact_key=True)
        return "sent"
    devices = _devices(user)
    if not devices or len(devices) > 8:return "skipped"
    if notice.get("devices") is not None and notice["devices"] != devices:return "skipped"
    if not notice.get("channel_id"):
        notice["devices"] = devices
        _checkpoint(config, row, notice)
        _assert_claim(row)
        notice["channel_id"] = transport.open_dm(devices, row.event_id)
    if not notice.get("event_payload"):
        from agent_runtime import native_crypto
        notice["event_payload"] = native_crypto.sign_event(transport.notifier_key(), kind=9,
            created_at=int(row.created_at.timestamp()), tags=[["h", notice["channel_id"]], ["mlai-founder-transition", row.event_id]] + [["p", key] for key in devices],
            content=_chat_text(notice))
        _checkpoint(config, row, notice)
    user = _current(config, notice, now=timezone.now())
    if user is None or _devices(user) != devices:return "skipped"
    _assert_claim(row)
    transport.post_event(notice["event_payload"])
    return "sent"


def drain(now=None, *, limit=25, clock=time.monotonic):
    """Recover lost acknowledgements with frozen payloads inside the provider window."""
    now = now or timezone.now()
    counts = {"sent": 0, "skipped": 0, "retry": 0}
    rows = ContentFactoryCallbackEvent.objects.filter(event_type=EVENT_TYPE, processed_at__isnull=True).filter(
        Q(claimed_at__isnull=True) | Q(claimed_at__lt=now - LEASE)).order_by("created_at")[:max(0, min(limit, 100))]
    deadline = clock() + 1.5
    for row in rows:
        if clock() >= deadline:break
        config = OrganizationContentConfig.objects.select_related("organization").filter(organization_id=row.job_id).first()
        notice = deepcopy(mapping(mapping(mapping(getattr(config, "pillar_strategy", None)).get("founder_notices")).get("outbox")).get(row.event_id))
        due = _moment(notice.get("next_at"))
        if due and due > now:continue
        claimed = ContentFactoryCallbackEvent.objects.filter(pk=row.pk, processed_at__isnull=True).filter(
            Q(claimed_at__isnull=True) | Q(claimed_at__lt=now - LEASE)).update(claimed_at=now)
        if not claimed:continue
        row.claimed_at = now
        try:
            # Never retry outside Resend's 24-hour idempotency retention.
            if not config or not notice or now - row.created_at >= RETRY_WINDOW:
                outcome = "skipped"
            else:
                outcome = _deliver(row, config, notice, now=now)
        except NoticeFenced:
            ContentFactoryCallbackEvent.objects.filter(pk=row.pk, claimed_at=now, processed_at__isnull=True).update(claimed_at=None)
            counts["retry"] += 1
            continue
        except Exception as exc:
            from .website_notification_transport import NotificationTransportError
            if isinstance(exc, NotificationTransportError) and not exc.retryable:
                ContentFactoryCallbackEvent.objects.filter(pk=row.pk, claimed_at=now).update(processed_at=now, claimed_at=None)
                counts["skipped"] += 1
                continue
            logger.warning("founder_transition_retry event_id=%s error_type=%s", row.event_id, type(exc).__name__)
            if config and notice:
                notice["next_at"] = (now + timedelta(minutes=2)).isoformat()
                try:
                    _checkpoint(config, row, notice)
                except NoticeFenced:
                    pass
            ContentFactoryCallbackEvent.objects.filter(pk=row.pk, claimed_at=now).update(claimed_at=None)
            counts["retry"] += 1
            continue
        ContentFactoryCallbackEvent.objects.filter(pk=row.pk, claimed_at=now).update(processed_at=now, claimed_at=None)
        counts[outcome] += 1
    return counts


def _observe_discovery(config, *, now, budget):
    from .discovery_handoff import pending_discovery

    run = pending_discovery(config)
    item = "research:" + run.run_id if run else None
    notices = mapping(mapping(config.pillar_strategy).get("founder_notices"))
    previous = mapping(notices.get("last"))
    for key, record in previous.items():
        if key.startswith("research:") and key != item and mapping(record).get("state") == "your_turn":
            observe(config, key, {"state": "done", "ask": None}, now=now, budget=budget)
    if run is None:
        return 0
    already_announced = any(mapping(row).get("item") == item and mapping(row).get("event") == "research_ready"
                            for row in mapping(notices.get("outbox")).values())
    return observe(config, item, {"state": "your_turn", "ask": "choose_research_topic",
        "run": run, "run_id": run.run_id, "already_announced": already_announced},
        now=now, budget=budget)


def run_transition_sweep(now=None, limit=None):
    """Observe bounded current P2 items, queue once, then drain recipient messages."""
    if not getattr(settings, "MY_STARTUP_TRANSITION_NOTIFICATIONS_ENABLED", False):
        return {"skipped": "flag_off"}
    from organizations.models import Organization
    from workflow_runs.models import ContentFactoryRun
    from . import founder_journey as journeys
    now = now or timezone.now()
    ceiling = max(0, min(int(limit if limit is not None else 50), 500))
    cursor = cache.get("founder-transitions:cursor", 0)
    cursor = cursor if type(cursor) is int else 0
    query = OrganizationContentConfig.objects.select_related("organization").annotate(
        has_runs=Exists(ContentFactoryRun.objects.filter(organization_id=OuterRef("organization_id")))).filter(
        Q(has_runs=True) | Q(website_connection__isnull=False) | Q(pillar_strategy__founder_notices__isnull=False) | Q(pillar_strategy__startup_team__requests__isnull=False)
        | Q(article_system__has_key="github_owner_request")).order_by("organization_id")
    configs = list(query.filter(organization_id__gt=cursor)[:ceiling])
    if not configs and cursor:configs = list(query[:ceiling])
    if configs:cache.set("founder-transitions:cursor", configs[-1].organization_id, 3600)
    created = checked = 0
    budget = first_run_budget()
    for candidate in configs:
        with transaction.atomic():
            Organization.objects.select_for_update().only("pk").get(pk=candidate.organization_id)
            config = OrganizationContentConfig.objects.select_for_update().get(pk=candidate.pk)
            config.organization = candidate.organization
            checked += 1
            runs = ContentFactoryRun.objects.filter(organization=config.organization).order_by("-created_at", "-pk")[:20]
            setup_run = None
            for run in runs:
                if journeys.is_hidden_run(run):continue
                article = run.workflow in {"article_generation", "direct_generate", "confirmed_topic", "article_revision", "content_factory_article"}
                setup = run.workflow in {"article_system_setup", "hosted_native_verification"}
                if not article and not setup:continue
                if setup:
                    setup_run = run
                    break
                state = item_state(config.organization, run, config=config, now=now)
                if state is not None:
                    created += observe(config, "article:" + run.run_id, state, now=now, budget=budget)
            created += _observe_discovery(config, now=now, budget=budget)
            website = website_item_state(config, now=now, setup_run=setup_run)
            if website is not None:
                created += observe(config, "website:" + str(config.organization_id), website, now=now, budget=budget)
            owner_item = OWNER_REQUEST_ITEM + str(config.organization_id)
            owner_request = owner_request_item_state(config, now=now)
            if owner_request is None and mapping(mapping(mapping(mapping(config.pillar_strategy).get("founder_notices")).get("last")).get(owner_item)).get("state") == "your_turn":
                # The request cleared (connected, or forgotten): record it so
                # reminders stop and the staff alert resolves.
                owner_request = {"state": "done", "ask": None, "run_id": None}
            if owner_request is not None:
                created += observe(config, owner_item, owner_request, now=now, budget=budget)
            requests = mapping(mapping(config.pillar_strategy).get("startup_team")).get("requests")
            pending = projection.optional("founder_tools.startup_team", "pending_request_ids", config.organization, default=[]) if requests and getattr(settings, "MY_STARTUP_TEAM_ENABLED", False) else []
            for identifier in pending:
                created += observe(config, "team:" + str(identifier), {"state": "your_turn", "ask": "approve_join_request"}, now=now, budget=budget)
    return {"checked": checked, "queued": created, "first_run_deferred": budget["deferred"], **drain(now)}


def _notify(organization, item, event, *, only_user=None, **state):
    if not owns_notifications(organization):return 0
    from organizations.models import Organization
    with transaction.atomic():
        Organization.objects.select_for_update().get(pk=organization.pk)
        config = OrganizationContentConfig.objects.select_for_update().filter(organization=organization).first()
        if config is None:return 0
        config.organization = organization
        return _reserve(config, item, event, {"state": event, **state}, now=timezone.now(), only_user=only_user)


def notify_website_work(organization, item, *, subject, body, button, link="", user=None):
    """Say how work on a website went (``website_adapter.tell``), once for each ``item``. Without a link the button opens
    the startup in the app."""
    return _notify(organization, item, "website_work", only_user=user, said=(subject, body, button), link=link)


def notify_staff_fixing(organization, op, event):
    """Tell the founder how a staff fix stands (plan B25): one notice per fix and event."""
    if event not in {"staff_fixing_update", "staff_fixing_cant_be_done"}:
        raise ValueError("Unknown staff-fixing notice")
    since = str(((op.receipt or {}).get("staff_fixing") or {}).get("since") or "")
    return _notify(organization, f"website:staff-fixing:{op.pk}:{since}", event)


def notify_team_resolved(organization, item, *, by_user):
    """Staff's audited resolution queues one private message per current recipient."""
    if not getattr(by_user, "is_active", False) or not getattr(by_user, "is_staff", False):return 0
    return _notify(organization, item, "team_resolved")


def notify_verified_research_ready(run, *, evidence_id):
    """Reserve the existing durable outbox only for current verified choices."""
    from organizations.models import Organization
    from workflow_runs.models import ContentFactoryRun
    from .run_topic_delivery import verified_topic_delivery
    from .run_execution_control import require_current_principal
    if not owns_notifications(run.organization):
        return 0
    with transaction.atomic():
        Organization.objects.select_for_update().get(pk=run.organization_id)
        current = ContentFactoryRun.objects.select_for_update().get(pk=run.pk)
        require_current_principal(current)
        proof = verified_topic_delivery(current, evidence_id=evidence_id, current=True)
        if proof is None:
            return 0
        config = OrganizationContentConfig.objects.select_for_update().filter(organization_id=current.organization_id).first()
        if config is None:
            return 0
        config.organization = current.organization
        return _reserve(config, "research:" + current.run_id, "research_ready",
            {"state": "ready:" + evidence_id, "run_id": current.run_id,
             "topic_choices": current.workflow == "auto_discovery" and current.status == "awaiting_confirmation"}, now=timezone.now())


def notify_join_approved(organization, *, member_user):
    """Notify only the newly approved member, after current membership resolves."""
    return _notify(organization, "team:approved:" + str(member_user.pk), "join_approved", only_user=member_user)


def notify_member_joined(organization, *, member_user):
    """The owner sees a first name; no member email crosses recipient boundaries."""
    if projection.optional("founder_tools.startup_team", "viewer_role", member_user, organization) != "member":return 0
    first = str(getattr(member_user, "first_name", "") or "").split()
    name = first[0] if first and "@" not in first[0] else "Someone"
    return _notify(organization, "team:joined:" + str(member_user.pk), "member_joined", first_name=name)
