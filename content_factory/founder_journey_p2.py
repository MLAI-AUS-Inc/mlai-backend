"""What the founder journey and its letters share: whom we can write to, where a link leads, and the lines they both use."""
from __future__ import annotations

from urllib.parse import quote, urlencode, urlsplit

from django.conf import settings

from . import p2_foundation


def mapping(value):
    return value if isinstance(value, dict) else {}


def optional(module, name, *args, default=None, **kwargs):
    """Call an optional package seam; absence or failure grants no authority."""
    function = p2_foundation._optional(module, name)
    if function is None:
        return default
    try:
        return function(*args, **kwargs)
    except Exception:
        return default


def verified_email(user):
    """An active account with a verified email can receive an email notice."""
    return bool(user and getattr(user, "is_active", False) and getattr(user, "email_verified_at", None)
                and str(getattr(user, "email", "") or "").count("@") == 1)


def emailable(organization, user):
    """Project the email promise only for a reachable, verified recipient."""
    return bool(verified_email(user) and str(getattr(settings, "RESEND_API_KEY", "") or "")
                and getattr(settings, "MY_STARTUP_TRANSITION_NOTIFICATIONS_ENABLED", False))


def recipient_checks_enabled(organization):
    """Enforce team recipient fences even when the recovery-policy switch is off."""
    return bool(any(getattr(settings, name, False) for name in (
        "MY_STARTUP_TEAM_ENABLED", "MY_STARTUP_TRANSITION_NOTIFICATIONS_ENABLED", "ARTICLES_FAILURE_POLICY_V2_ENABLED")))


def destination(organization, company_id, *, run_id=None, ask=None, item=None):
    """Links carry only company/run identifiers, never recipient or cohort data."""
    origin = str(getattr(settings, "COMMUNITY_CHAT_FRONTEND_URL", "") or "https://chat.mlai.au").rstrip("/")
    try:
        parts = urlsplit(origin)
        if parts.scheme != "https" or not parts.hostname or parts.username or parts.password or parts.query or parts.fragment or parts.path not in {"", "/"}:
            return None
    except ValueError:
        return None
    if ask == "choose_research_topic" and run_id:
        return origin + "/my-startup/runs/" + quote(str(run_id), safe="") + "?" + urlencode(
            {"company_id": str(company_id), "topic_selection": "1"})
    if run_id and str(item or "").startswith("research:"):
        return origin + "/my-startup/articles/ideas?" + urlencode({"company_id": str(company_id), "runId": str(run_id)})
    if ask == "approve_join_request" or str(item or "").startswith("team:"):
        path = "team"
    elif (ask in {"authorize_github", "waiting_github_owner_approval", "choose_repository"}
          or str(item or "").startswith(("website:", "github-owner:"))):
        path = "website"
    else:
        path = ""
    return origin + "/my-startup/" + path + "?" + urlencode({"company_id": str(company_id)})


# The asks that need no facts beside them: the ask, the stage, and the words.
_ASKS = {
    "ask_review_draft": ("review_draft", "review", "Your draft is ready", None, "Read your article"),
    "ask_describe_customer": ("describe_customer", "writing", "Who is your typical customer?",
                              "One short answer and we'll start your article.", "Describe your customer"),
    "ask_agree_terms": ("agree_terms", "writing", "Our terms were just updated", "Please tick to agree again.",
                        "Agree to the terms"),
    "ask_authorize_github_revoked": ("authorize_github", "setup", "MLAI can't read your website on GitHub any more", None,
                                     "Give access on GitHub"),
    "ask_approve_join_request": ("approve_join_request", "writing", "Someone asked to join your team", None,
                                 "Review request"),
}


def _points_line(outcome):
    """What became of the points of an article that couldn't be written."""
    state = outcome.get("state")
    if state in {None, "pending"}:
        return "We're checking the points for this article."
    if state == "refunded":
        return f"Refunded {outcome.get('points', 0)} points."
    if state in {"charged", "kept"}:
        return f"This article used {outcome.get('points') or 0} points."
    return "No charge."


def _still_free(run, outcome):
    from .first_article_entitlement import entitled_request, tries_left
    return bool(run and outcome.get("state") == "no_charge" and entitled_request(mapping(run.run_request))
                and tries_left(run))


def line(copy_id, *, run=None, outcome=None):
    """An ask, or ``stopped``: the article that ``run`` should have brought. ``outcome`` is what became of its points."""
    run_id = getattr(run, "run_id", None)
    shared = {"copyId": copy_id, "runId": run_id, "supportCode": None}
    if copy_id == "stopped":
        free = _still_free(run, outcome or {})
        kind, label = ("write_first_article", "Write my first article · free") if free else ("write_article", "Try another topic")
        return {**shared, "stage": "done", "state": "done", "headline": "We couldn't write this one",
                "body": "Your free article is still waiting for you." if free else _points_line(outcome or {}),
                # With a run, "write an article" means that one again (founder_articles.unwritten). Here it is about another topic.
                "action": None, "next": {"kind": kind, "label": label, "runId": run_id if free else None, "url": None}}
    ask, stage, headline, body, label = _ASKS[copy_id]
    if ask == "review_draft":
        from founder_articles.runs import READY
        body = READY
    return {**shared, "stage": stage, "state": "your_turn", "headline": headline, "body": body,
            "action": {"id": ask, "label": label, "url": None}, "next": None}
