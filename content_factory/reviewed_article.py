"""Map a re-authorised brief to the private writer. No grant, charge or dispatch here."""
from copy import deepcopy

from django.conf import settings

from .article_briefs import BriefError
from .article_briefs_store import locked_briefs
from .editorial_catalog import article_brief_for_catalog


def can_use_article_only_reader(context, user):
    """Use the same locked rights check at review and on a fresh worker admission."""
    if not settings.MY_STARTUP_ARTICLE_ONLY_READER_ENABLED:
        return False
    try:
        with locked_briefs(context, user, write=True) as scope:
            return scope.can_use_one_off
    except BriefError:
        return False


def _changed():
    return BriefError(409, "review_changed", "Review the article details again before ordering.")


def _line(value):
    if not isinstance(value, str) or not value.strip() or len(value) > 1000:
        raise _changed()
    return value


def _reader_plan(reader_task, distinct_contribution, acceptance_criteria):
    if not isinstance(acceptance_criteria, list) or not 1 <= len(acceptance_criteria) <= 30:
        raise _changed()
    return {
        "reader_task": _line(reader_task),
        "distinct_contribution": _line(distinct_contribution),
        "acceptance_criteria": [_line(item) for item in acceptance_criteria],
    }


def writer_fields(review, *, strategy, reader_task, distinct_contribution, acceptance_criteria):
    """Project only a server-resolved review, inside the caller's admission transaction.

    The command owns actor, active site/profile versions, byline and voice checks,
    approved plan, company context, idempotency and billing. No request mapping
    or personal brief is forwarded wholesale. A one-off reader still requires
    an independent live check at admission and at the worker.
    """
    if "privateNotes" in review or "activeOperations" in review:
        raise _changed()
    market, reader, author = review["articleMarket"], review["reader"], review["author"]
    if not market or not reader or not author or not review["reviewTitle"].strip():
        raise _changed()
    instructions = {
        "version": 1,
        "notes": review["writerNotes"],
        "voice": deepcopy(review["voice"]),
        "outline": list(review["outline"]),
        "article_market": {key: value for key, value in market.items() if value},
    }
    plan = _reader_plan(reader_task, distinct_contribution, acceptance_criteria)
    ending = review["ending"] or {}
    if reader["mode"] == "article_only":
        if not settings.MY_STARTUP_ARTICLE_ONLY_READER_ENABLED or ending.get("mode") not in (None, "none"):
            raise _changed()
        instructions["article_only_reader"] = {
            "description": reader["description"], **plan,
            "no_offer_reason": _line(ending.get("reason", "One-off reader without an offer.")),
        }
        editorial = None
    elif reader["mode"] == "approved":
        decision = {"audience_id": reader["id"], "audience_version": reader["version"],
                    "country": market["country"], **plan}
        if ending.get("mode") == "offer":
            decision.update(conversion_intent="offer", offer_id=ending["id"], offer_version=ending["version"])
        else:
            decision.update(conversion_intent="none", no_offer_reason=_line(ending.get("reason", "No offer selected.")))
        try:
            editorial = article_brief_for_catalog(strategy, {"editorial_brief": decision})
        except ValueError:
            raise _changed() from None
    else:
        raise _changed()
    selected = review["selection"] or {}
    fields = {
        "saved_article": True, "delivery_mode": "content_only", "delivery_mode_confirmed": True,
        "topic": review["reviewTitle"], "target_keyword": selected.get("query") or review["reviewTitle"],
        "author_id": author["id"], "default_author_name": author["name"],
        "editorial_brief": editorial, "reviewed_instructions": instructions,
    }
    # Description-only suggestions have no discovery run or measured keyword.
    if selected.get("runId"):
        fields.update(source_run_id=selected["runId"], topic_candidate_id=selected["candidateId"])
    return fields
