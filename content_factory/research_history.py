"""Startup-scoped discovery history and a prospective manual-topic receipt.

The caller supplies an authorised startup context. Reads never refresh a worker,
order an article, consume a grant or change a schedule.
"""

from copy import deepcopy
from hashlib import sha256
import json

from django.db import transaction
from django.db.models import Q
from django.utils import timezone

from founder_articles.runs import being_written
from organizations.models import Organization
from workflow_runs.models import ContentFactoryRun

from .island_research import topic_research_by_founder
from .models import KeywordStatus, ResearchedKeyword, TopicFeedback
from .research_delivery import (
    DELIVERY_KEY, DISCOVERY_ORIGINS, POLICY, VERSION, classify_delivery, unresolved, visible_results,
)
from .research_workspace import current_research_runs, research_config, research_paused
from .topic_coverage import AT_WORK, build_topic_coverage_memory, match_covered_topic
from .topic_feedback import normalize_topic_feedback_keyword
from .topic_metrics import search_observation
from .vibe_marketing_workflows import DISCOVERY_WORKFLOWS


DELIVERED = ("awaiting_confirmation", "completed")


def _options(result):
    """An explicit empty list is definitive. Missing/invalid data stays unresolved."""
    if not isinstance(result, dict):
        return None
    for source in (result, result.get("selection_data"), result.get("selection"), result.get("summary")):
        if not isinstance(source, dict):
            continue
        for name in ("options", "topic_options", "topics", "topic_candidates", "candidates", "keywords", "keyword_options"):
            if name in source:
                return source[name] if isinstance(source[name], list) else None
    return None


def _run_results(run, *, now):
    """Use all original options, before dashboard limits, ranking or keyword enrichment."""
    from .vibe_marketing_views import _canonicalize_topic_candidate_ids, _extract_topic_candidates_from_result

    options = _options(run.result)
    if options is None:
        return None
    parsed = _extract_topic_candidates_from_result({"options": options})
    if len(options) != len(parsed):
        return None
    for item in parsed:
        # Canonical IDs belong to the source run, never to an ID supplied
        # inside worker data. Keep the ordinary run-scoped ID format.
        item["sourceRunId"] = run.run_id
        if item["id"].startswith("topic:"):
            item["id"] = ""
    canonical = _canonicalize_topic_candidate_ids(parsed)
    rows = []
    request = run.run_request or {}
    reviewed = request.get("reviewed_research") or {}
    if not isinstance(reviewed, dict):
        return None
    for item, raw in zip(canonical, options):
        raw = raw if isinstance(raw, dict) else {}
        origin = raw.get("origin", "discovery")
        if origin not in (*DISCOVERY_ORIGINS, "carryover", "seed_fallback"):
            origin = "seed_fallback"
        if raw.get("novelty_type") == "carryover":
            origin = "carryover"
        query = item["keyword"]
        if (not query.strip() or not item["title"].strip() or len(item["id"]) > 512
                or max(len(query), len(item["title"])) > 32768):
            return None
        obs = search_observation(raw, query=query, admitted_at=run.created_at, delivered_at=now)
        row = {
            "runId": run.run_id, "candidateId": item["id"], "resultRevision": 1,
            "query": query, "title": item["title"], "origin": origin,
            "observation": obs, "difficulty": item.get("difficulty"),
            "selectableAtDelivery": None, "qualifiesAtDelivery": None,
            "reason": "historical_result",
        }
        if request.get("preferred_audience_id"):
            row["readerId"] = request["preferred_audience_id"]
        if reviewed:
            row["market"] = {"country": reviewed.get("country"), "language": reviewed.get("language")}
        elif obs.get("market"):
            row["market"] = obs["market"]
        if "in_scope" in raw:
            row["inScope"] = raw["in_scope"] is True
        elif (reviewed and origin in DISCOVERY_ORIGINS and obs["kind"] == "estimate"
              and (request.get("custom_topic_keyword") or request.get("content_island_slug"))):
            # No semantic check means that only the exact reviewed seed can count.
            row["inScope"] = query in reviewed.get("seed_keywords", [])
        rows.append(row)
    return rows


def _availability(org, rows, *, now, asked=False):
    """Recheck saved results against live coverage, work in progress, cooldowns and dismissals.

    ``asked`` is for the results of a search that a founder started. Passing over a suggestion once, also long ago,
    doesn't block what they ask for now. Only what they dismiss, an article that covers it and one at work do.
    """
    if not rows:
        return []
    keys = {normalize_topic_feedback_keyword(item["query"]) for item in rows}
    declined = set(TopicFeedback.objects.filter(
        organization=org, feedback_type="declined", restored_at__isnull=True, keyword_normalized__in=keys,
    ).values_list("keyword_normalized", flat=True))
    keywords = {item.keyword_normalized: item for item in ResearchedKeyword.objects.filter(
        organization=org, keyword_normalized__in=keys,
    )}
    memory = build_topic_coverage_memory(org, at_work=being_written(org), skips=not asked)
    result = []
    for row in rows:
        key = normalize_topic_feedback_keyword(row["query"])
        keyword = keywords.get(key)
        match = match_covered_topic(keyword=row["query"], title=row["title"], memory=memory)
        reason = None
        if key in declined:
            reason = "dismissed"
        elif (match and match.reason == AT_WORK) or (keyword and keyword.status == KeywordStatus.IN_PROGRESS):
            reason = "in_progress"
        elif keyword and keyword.status == KeywordStatus.SKIPPED and not asked:
            reason = "skipped"
        elif match or (keyword and (keyword.status == KeywordStatus.WRITTEN or keyword.written_article_id)):
            reason = "already_covered"
        elif keyword and keyword.cooldown_until and keyword.cooldown_until > now and not asked:
            reason = "cooldown"
        elif row.get("inScope") is False or row.get("reason") == "out_of_scope":
            reason = "out_of_scope"
        # ``covered`` stays on the server: it knows the article that idea_search names.
        result.append({**row, "selectableNow": reason is None, "covered": match,
                       **({"deliveryReason": row["reason"], "reason": reason} if reason else {})})
    return result


def _runs(org):
    return ContentFactoryRun.objects.filter(
        organization=org, domain=org.domain, workflow__in=DISCOVERY_WORKFLOWS,
    )


def delivered_runs(org, config):
    """A delivered result stays usable even if a later worker update reports failure."""
    return current_research_runs(_runs(org), config).filter(
        Q(status__in=DELIVERED) | Q(result__has_key=DELIVERY_KEY, run_request__settlement_policy=POLICY)
    )


def shown_delivery(snapshot):
    """The frozen delivery, counting the ideas that came with a number, as a founder can count them on the page.

    ``qualifying`` decides what a search costs, so it leaves out an idea that an earlier search found already. On the
    page that read as "None of the 3 ideas come with search numbers", right above three numbers.
    """
    delivery, measured = snapshot["delivery"], sum(
        (row.get("observation") or {}).get("kind") == "estimate" for row in snapshot["results"])
    if not delivery.get("classificationFrozen") or not measured:
        return delivery
    return {**delivery, "qualifying": measured, "state": "complete" if measured == delivery["requested"] else "partial"}


def delivered_rows(run, *, now):
    """What one run delivered, before it is checked against what happened since. None while that isn't certain."""
    snapshot = run.result.get(DELIVERY_KEY) if isinstance(run.result, dict) else None
    if snapshot:
        return [{**item, "market": snapshot["market"]} for item in snapshot["results"]]
    if (run.run_request or {}).get("settlement_policy") == POLICY:
        # The delivery path owns classification. A read cannot decide what
        # was available earlier or release a pending grant.
        return None
    rows = _run_results(run, now=now)
    # Historical callbacks may still replace the option at a particular
    # position. A content revision prevents an old selection from silently
    # accepting a different title, query or evidence under that ID.
    for row in rows or ():
        encoded = json.dumps(row, ensure_ascii=False, sort_keys=True).encode()
        row["resultRevision"] = int(sha256(encoded).hexdigest()[:13], 16) + 1
    return rows


def _left_out(run):
    """Searches that the run passed over itself, because an article covers them. Checked again like its ideas.

    The run also names the article, which it knows by its meaning. Words alone wouldn't find it again.
    """
    told = run.result.get("idea_search") if isinstance(run.result, dict) else None
    rows = told.get("covered") if isinstance(told, dict) else None
    return [{"query": row["query"][:500], "title": str(row.get("article") or row["query"])[:500], "reason": "", "observation": {
        "kind": "estimate", "value": row["searches"]} if type(row.get("searches")) is int else {}}
        for row in (rows if isinstance(rows, list) else ())[:20]
        if isinstance(row, dict) and isinstance(row.get("query"), str) and row["query"].strip()]


def open_run(context, run_id, *, selected_id=None, left_out=False):
    """``research_run`` for the server itself: every result with all that is known about it, and the run.

    With ``left_out`` also the searches that the run passed over because an article covers them.
    """
    # A legacy article invitation does not include access to discovery.
    if getattr(context, "role", "owner") != "owner":
        return None
    org = context.organization
    config = research_config(org)
    run = _runs(org).filter(run_id=run_id).first()
    if run is None:
        return None
    base = {"version": VERSION, "runId": run.run_id, "results": [], "delivery": None, "run": run, "leftOut": []}
    if research_paused(config) or not current_research_runs(_runs(org).filter(pk=run.pk), config).exists():
        return {**base, "state": "retired"}
    now, asked = timezone.now(), topic_research_by_founder(run)
    passed = _left_out(run) if left_out and run.status in (*DELIVERED, "failed") else []
    snapshot = run.result.get(DELIVERY_KEY) if isinstance(run.result, dict) else None
    if run.status not in DELIVERED and not snapshot:
        return {**base, "state": run.status, "leftOut": _availability(org, passed, now=now, asked=asked)}
    if snapshot:
        base["delivery"] = shown_delivery(snapshot)
    rows = delivered_rows(run, now=now)
    if rows is None:
        return {**base, "state": "unresolved"}
    current = _availability(org, [*rows, *passed], now=now, asked=asked)
    return {**base, "state": run.status if run.status in DELIVERED else "completed",
            "results": visible_results(current[:len(rows)], selected_id=selected_id), "leftOut": current[len(rows):]}


def research_run(context, run_id, *, selected_id=None):
    """Open an exact run by ID. Do not limit history to the latest dashboard results."""
    opened = open_run(context, run_id, selected_id=selected_id)
    if opened is None:
        return None
    fields = ("runId", "candidateId", "resultRevision", "query", "title", "origin", "observation",
              "difficulty", "selectableAtDelivery", "qualifiesAtDelivery", "selectableNow", "reason", "deliveryReason")
    return {**{key: value for key, value in opened.items() if key not in ("run", "leftOut")},
            "results": [{key: row[key] for key in fields if key in row} for row in opened["results"]]}


def resolve_result(results, selection):
    """Resolve one exact source revision. Never substitute an equivalent or the latest idea."""
    if type(selection.get("resultRevision")) is not int:
        return None
    keys = ("runId", "candidateId", "resultRevision")
    matches = [item for item in results if all(item[key] == selection.get(key) for key in keys)]
    if len(matches) != 1 or matches[0].get("selectableNow") is not True:
        return None
    item = matches[0]
    return {**{key: item[key] for key in keys}, "originalTitle": item["title"], "query": item["query"]}


def resolve_selection(context, selection):
    """Read the authoritative title and query for an authorised brief save or review."""
    run = research_run(context, selection["runId"], selected_id=selection["candidateId"])
    return resolve_result(run["results"], selection) if run else None


def _previous_results(org, config, *, exclude, now):
    """Use delivered options, not every keyword the provider considered."""
    history = delivered_runs(org, config).exclude(pk=exclude)
    for previous in history.only("run_id", "run_request", "result", "created_at").iterator(chunk_size=100):
        snapshot = previous.result.get(DELIVERY_KEY) if isinstance(previous.result, dict) else None
        if snapshot:
            for item in snapshot["results"]:
                yield {**item, "market": snapshot["market"]}
        elif (previous.run_request or {}).get("settlement_policy") != POLICY:
            # An unresolved prospective delivery cannot disqualify a concurrent
            # search. The organization lock orders confirmed deliveries.
            yield from _run_results(previous, now=now) or ()


def freeze_delivery(run, *, scope):
    """Freeze a confirmed prospective delivery, without claiming a grant or posting a ledger entry.

    Call inside the delivery path with the accepted server-side scope, before
    exposing choices. A replay reads the saved receipt. Never call on a GET.
    """
    from .dispatch_binding import run_is_dispatch_token_keyed
    from .founder_journey_alerts import is_automation_research, is_scheduler_run

    with transaction.atomic():
        org = Organization.objects.select_for_update(no_key=True).get(pk=run.organization_id)
        saved = _runs(org).select_for_update().get(pk=run.pk)
        result = saved.result or {}
        if DELIVERY_KEY in result:
            return deepcopy(result[DELIVERY_KEY])
        request = saved.run_request or {}
        if (saved.workflow != "auto_discovery" or is_scheduler_run(saved) or is_automation_research(saved)
                or request.get("notification_context") or request.get("daily_topic_policy")
                or request.get("settlement_policy") != POLICY):
            raise ValueError("Only admitted manual topic searches can be classified.")
        reviewed = request.get("reviewed_research") or {}
        kind = "saved_theme" if request.get("content_island_slug") else (
            "custom" if request.get("custom_topic_keyword") else "general"
        )
        if (not isinstance(reviewed, dict) or reviewed.get("version") != 1 or scope.get("kind") != kind
                or request.get("requested_topic_count") != scope.get("requestedTopicCount")
                or scope.get("market") != {"country": reviewed.get("country"), "language": reviewed.get("language")}
                or (kind == "custom" and request["custom_topic_keyword"] != scope.get("seed"))
                or (kind == "saved_theme" and request["content_island_slug"] != scope.get("themeSlug"))):
            raise ValueError("The delivery must match the reviewed discovery scope.")
        config = research_config(org)
        pending = unresolved(saved.run_id, scope.get("requestedTopicCount"))
        if (run_is_dispatch_token_keyed(saved) or saved.status not in DELIVERED or research_paused(config)
                or not current_research_runs(_runs(org).filter(pk=saved.pk), config).exists()):
            return pending
        now = timezone.now()
        rows = _run_results(saved, now=now)
        if rows is None:
            return pending
        available = _availability(org, rows, now=now, asked=True)
        for row in available:
            row["selectableAtDelivery"] = row["selectableNow"]
        snapshot = classify_delivery(
            run_id=saved.run_id, scope=scope, results=available, classified_at=now,
            previous_results=_previous_results(org, config, exclude=saved.pk, now=now),
        )
        if snapshot["delivery"]["classificationFrozen"]:
            snapshot["market"] = deepcopy(scope["market"])
            saved.result = {**result, DELIVERY_KEY: snapshot}
            saved.save(update_fields=["result", "updated_at"])
        return deepcopy(snapshot)
