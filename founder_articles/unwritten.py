"""An article that will not be written: once that is certain, its points go back and its founder is told.

A run that stopped can still bring an article. MLAI tries most of them again by itself, and half a draft is worth
keeping. Until both are ruled out, founders read that we are on it. Then the run is closed, for good and only once.
"""
from __future__ import annotations

from datetime import datetime, timedelta
import logging
from typing import Any, Dict, Mapping, Optional

from django.db import transaction
from django.utils import timezone

from .models import Article

logger = logging.getLogger(__name__)
STOPPED = ("failed", "blocked")
REASON = "not_written"
# Its founder stopped it, and the writer couldn't confirm that then.
STOPPED_ALONE = "stopped_without_the_writer"
# With these, and as long as nothing is decided, MLAI still tries a stopped run again by itself.
TRYING = (None, "wait", "retry", "resume")
SETTLED = timedelta(minutes=10)
# The next try is this late only when something is wrong on our side. The founder shouldn't wait for that too.
LATE = timedelta(hours=1)
# Why there is no article, in a founder's words. What isn't named here went wrong on our side.
ABOUT_THE_TOPIC = {
    "INSUFFICIENT_SOURCE_SUPPORT": "There were too few good sources about this topic.",
    # OpenAI's own filter stopped the same question twice. These are its names for that.
    **dict.fromkeys(("invalid_prompt", "bio_policy", "misalignment_policy_violation"), "Our writing service wouldn't write about this topic.")}
WHY = {**ABOUT_THE_TOPIC,
       "DATAFORSEO_UNAVAILABLE": "Our search service didn't answer, so there was nothing to write from.",
       "OPENAI_UNAVAILABLE": "Our writing service didn't answer for too long."}
OURS = "Something went wrong on our side."


def _mapping(value) -> Mapping:
    return value if isinstance(value, dict) else {}


def _receipt(run) -> Mapping:
    return _mapping(_mapping(run.result).get("article_terminal_refund"))


def settles(run) -> bool:
    """Whether it is decided here what becomes of a run and its points, and by none of the older ways."""
    from .runs import marked

    return marked(run) and run.status not in ("cancelled", "denied")


def ended_at(run) -> datetime:
    return max(filter(None, (run.last_event_emitted_at, run.updated_at)))


def given_up(run, now: Optional[datetime] = None) -> bool:
    """Whether nothing will try a stopped run again."""
    from content_factory.failure_policy_engine import policy_mode
    from content_factory.website_goal import stamp

    healing = _mapping(_mapping(run.result).get("self_heal_v1"))
    if healing.get("last_action") not in TRYING:
        return True
    due = stamp(healing.get("next_at"))
    if _mapping(healing.get("pending_action")).get("state") in ("reserved", "uncertain") and healing.get("history"):
        # The writer has not said yes to this try yet. Asking it again every few minutes doesn't start the clock anew.
        due = stamp(_mapping(healing["history"][-1]).get("at")) or due
    due = max(filter(None, (due, ended_at(run))))
    return (now or timezone.now()) - due >= (LATE if policy_mode(run.organization) == "policy" else SETTLED)


def closed(run) -> bool:
    """Whether a run was closed here. Nothing tries it again, and no draft of it is taken in."""
    return _receipt(run).get("settlement_reason") == REASON


def stopped_alone(run) -> bool:
    """Whether a founder stopped a run while its writer couldn't be reached, or didn't know the order by its name yet."""
    return _receipt(run).get("settlement_reason") == STOPPED_ALONE


def stop_alone(run, result: Mapping) -> Dict[str, Any]:
    """The result of a run that its founder stops now, when the writer gave no word on it.

    The stop counts from the press on: what was paid comes back, whatever the writer says later, because its founder never
    sees that draft. The writer hears of it as soon as it can be reached (runs.collect), and writes on until then."""
    from content_factory.article_publication_evidence import restart_reused_charge
    from content_factory.billing_lineage import paid_article_request
    from .runs import kept, marked

    receipt, request = _mapping(result.get("article_terminal_refund")), _mapping(run.run_request)
    decided = receipt.get("settlement_reason") in (REASON, STOPPED_ALONE) or receipt.get("status") in ("refunded", "not_required")
    if (not marked(run) or kept(run) or decided or result.get("article_cancellation_v1")
            or request.get("first_article_goal_operation_id")):
        return dict(result)
    owed = not restart_reused_charge(run)
    return {**result, "reconciliation_refund_pending": owed, "article_terminal_refund": {
        **receipt, "status": "pending" if owed else "not_required", "paid_obligation": paid_article_request(request),
        "job_id": run.run_id, "settlement_reason": STOPPED_ALONE, "writer_knows": False}}


def writer_knows(run) -> None:
    """The writer heard that a run was stopped, or has nothing of it to stop."""
    from workflow_runs.models import ContentFactoryRun

    with transaction.atomic():
        current = ContentFactoryRun.objects.select_for_update(of=("self",)).get(pk=run.pk)
        if _receipt(current).get("writer_knows") is False:
            current.result = {**current.result, "article_terminal_refund": {**_receipt(current), "writer_knows": True}}
            current.save(update_fields=["result"])


def paid_back(run) -> bool:
    """Whether the points of a run are back, whoever gave them back. A founder is told to press again then."""
    from content_factory.billing_lineage import original_article_spend_for_run
    from roo.models import Ledger

    spend = original_article_spend_for_run(run)
    return spend is not None and Ledger.objects.filter(kind="REFUND", refund_of=spend).exists()


def over(run) -> bool:
    """Whether a run ended without an article, and not because its founder stopped it."""
    from content_factory.founder_journey import is_owner_initiated_stop
    from .runs import kept, marked

    return closed(run) or (run.status in ("cancelled", "denied") and marked(run) and not kept(run)
                           and not is_owner_initiated_stop(run))


def topic_at_fault(run) -> bool:
    """Whether the topic was why there is no article. Only then does a founder need another one."""
    from content_factory.founder_journey_alerts import run_stop_code

    return run_stop_code(run.result) in ABOUT_THE_TOPIC


def ordered(run) -> Dict[str, Any]:
    """What a founder chose for an article beside its words, so that the apps can fill it in when it is written again.

    It is said once the run is over. Until then its topic isn't among the topics to choose from, so an app whose list is
    from before that finds no order in it, and reads the list anew."""
    from .runs import marked

    request = _mapping(run.run_request)
    brief = _mapping(request.get("editorial_brief"))
    if not (marked(run) and brief.get("audience_id") and over(run)):
        return {}
    return {"topicCandidateId": request.get("topic_candidate_id") or None, "authorId": request.get("author_id") or None,
            "audienceId": brief["audience_id"], "country": brief.get("country"), "offerId": brief.get("offer_id"),
            "readerTask": brief.get("reader_task"), "contribution": brief.get("distinct_contribution"),
            "criteria": brief.get("acceptance_criteria")}


def _to_close(run) -> bool:
    return (run.status in STOPPED and not closed(run) and given_up(run)
            and not Article.objects.filter(run_id=run.pk).exists())


def close(run) -> bool:
    """Close a stopped run that brought no draft, and give back what its founder paid. True when that was done now."""
    from content_factory.article_publication_evidence import restart_reused_charge
    from content_factory.billing_lineage import paid_article_request
    from content_factory.founder_journey_alerts import run_stop_code
    from organizations.models import Organization
    from workflow_runs.models import ContentFactoryRun

    if not _to_close(run):
        return False
    with transaction.atomic():
        # In the order in which everything that gives points back takes its locks. The writer reports on its runs all the
        # time, and each report adds rows that belong to the startup. With the stronger lock it and we would wait for each
        # other (no_key).
        Organization.objects.select_for_update(no_key=True).filter(pk=run.organization_id).first()
        current = ContentFactoryRun.objects.select_for_update(of=("self",)).select_related("organization").get(pk=run.pk)
        if not _to_close(current):
            return False
        receipt = dict(_receipt(current))
        if receipt.get("status") not in ("refunded", "not_required"):
            # Another try took the points with it. They come back from there, if they have to.
            receipt["status"] = "not_required" if restart_reused_charge(current) else "pending"
        current.result = {
            **_mapping(current.result), "reconciliation_refund_pending": receipt["status"] == "pending",
            "article_terminal_refund": {
                "paid_obligation": paid_article_request(_mapping(current.run_request)), "job_id": current.run_id,
                "error_code": run_stop_code(current.result)[:100], **receipt, "settlement_reason": REASON}}
        current.resume_available = False
        current.save(update_fields=["result", "resume_available"])
    run.result, run.resume_available = current.result, False
    logger.info("founder_article_unwritten run=%s status=%s code=%s", run.run_id, run.status, run_stop_code(run.result))
    give_back(run)
    return True


def give_back(run) -> None:
    """Return the points of a closed run, or its free article, and free its topic. Nothing of it is done twice."""
    from content_factory.reconciliation import _refund_failed_run
    from content_factory.vibe_marketing_views import _release_failed_article_keyword

    try:
        if _mapping(run.result).get("reconciliation_refund_pending"):
            _refund_failed_run(run, reason="This article could not be written.")
            run.refresh_from_db(fields=["result"])
        _release_failed_article_keyword(run.organization, run)
    except Exception:
        # As long as the points are owed, every minute tries again.
        logger.exception("The points of run %s could not be given back.", run.run_id)


def name_of(run) -> str:
    """The article as its founder asked for it."""
    from content_factory.vibe_marketing_views import _article_draft_title_keyword

    title = " ".join(_article_draft_title_keyword(run)[0].split())
    return f"\u201c{title[:120]}\u201d" if title else "your article"


def points(run) -> Dict[str, Any]:
    """What became of the points of a run that is over, as the apps read it."""
    from content_factory.billing_lineage import original_article_spend_for_run, paid_article_request

    result, status = _mapping(run.result), _receipt(run).get("status")
    # Its founder stopped it when the draft was as good as there. Nothing goes back then.
    kept = not status and bool(result.get("article_cancellation_v1")) and not result.get("reconciliation_required")
    if (status == "refunded" or kept) and (spend := original_article_spend_for_run(run)):
        return {"state": "kept" if kept else "refunded", "points": -spend.delta_microroo // 1_000_000}
    if status == "not_required" or not paid_article_request(_mapping(run.run_request)):
        return {"state": "no_charge", "points": None}
    return {"state": "pending", "points": None}


def last_word(run) -> Dict[str, Any]:
    """The step for a run that is over: why there is no article, what became of the points, and the way on.

    Its topic is free again with the points. Only when the topic was at fault does a founder need another one. Otherwise
    the way on names the run, and the apps offer to write that article again."""
    from content_factory.founder_journey_alerts import run_stop_code
    from content_factory.founder_journey_p2 import line

    outcome = points(run)
    said = line("stopped", run=run, outcome=outcome)
    said["body"] = f"{WHY.get(run_stop_code(run.result), OURS)} {said['body']}"
    # There is no article, so it is no "Done", which is what the phone app writes above a state of that name.
    said["state"], said["settling"] = None, outcome["state"] == "pending"
    if not topic_at_fault(run) and said["next"]["kind"] == "write_article":
        said["next"].update(label="Try again", runId=run.run_id)
    return said


def after_their_stop(run, decision: Mapping) -> Dict[str, Any]:
    """The step for the page of an article that its founder stopped: what became of the points, whatever else waits for
    them. ``decision`` is their next step. It stays only when it is to write another article."""
    from content_factory.founder_journey_p2 import line

    outcome, further = points(run), _mapping(decision["next"])
    body = f"This article used {outcome['points']} points." if outcome["state"] == "kept" else line("stopped", run=run, outcome=outcome)["body"]
    another = decision["state"] is None and further.get("kind") in ("write_article", "write_first_article")
    return {"stage": "first_article", "state": None, "headline": "You stopped this article", "body": body, "action": None,
            "next": further if another else None, "holdingReason": None, "runId": run.run_id, "supportCode": None,
            "settling": outcome["state"] == "pending"}
