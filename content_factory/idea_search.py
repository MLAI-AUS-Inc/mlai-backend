"""A founder's search for article ideas, in the words and numbers that they read.

Three stops: your idea, Roo looks, you pick. What stands on them comes from here, so that the web, the Mac, the phone
and the message say the same. A number is shown only when the search or the search provider reported it, and a line is
ticked off only when it is done. Nothing here starts, charges or changes anything.
"""
from __future__ import annotations

from datetime import timedelta
import math
from statistics import quantiles

from django.core.cache import cache
from django.utils import timezone

from . import billing, first_article_entitlement as grants
from .article_briefs_store import open_briefs
from .dispatch_models import ContentFactoryDispatchOutbox
from .founder_journey_alerts import run_stop_code
from .island_research import topic_research_by_founder
from .research_delivery import DISCOVERY_ORIGINS, POLICY, topic_identity
from .research_history import (
    DELIVERED, _availability, _options, _runs, current_research_runs, delivered_rows, delivered_runs, open_run,
)
from .research_workspace import research_config, research_paused
from .reviewed_library import articles_behind
from .topic_metrics import competition_words, growth_words, topic_metric_payload

#: What the search reports about itself while it runs, and again with its result.
REPORT = "idea_search"
LINES = (
    ("articles", "Reading your articles", "Read your articles"),
    ("searches", "Looking up what people type into Google", "Looked up what people type into Google"),
    ("used", "Leaving out what you’ve already written about", "Left out what you’ve already written about"),
    ("ideas", "Picking the best and giving each a title", "Picked the best and gave each a title"),
)
_STAGES = [name for name, _, _ in LINES]
# A search that doesn't report its stage yet says only which of its three steps it is at.
_STEPS = {"load_context": 0, "research_sources": 1, "finalize": 3}
_ACTIVE = ("queued", "pending", "starting", "running", "processing", "in_progress")
_FOUND_NOTHING = ("NO_OPPORTUNITIES",)
_AWAY = {"DATAFORSEO_UNAVAILABLE": "The service that counts Google searches didn’t answer.",
         "OPENAI_UNAVAILABLE": "The service that compares the ideas didn’t answer."}
_COUNTRIES = {"AU": "Australia", "CA": "Canada", "GB": "the United Kingdom", "IE": "Ireland", "IN": "India",
              "NZ": "New Zealand", "SG": "Singapore", "US": "the United States"}

# How long a search takes: between these two, half of the newest ones were done.
_NEWEST, _ENOUGH, _LATELY, _HOUR, _HELD_FOR_HOURS = 20, 5, timedelta(days=60), 3_600, 3_600
_USUAL = (60, 180)
_LONGER = timedelta(minutes=4)
_NEVER_READABLE = timedelta(minutes=30)
# The worker says that a search failed, and a moment later why. Only then is it over.
_WHY_FOLLOWS = timedelta(seconds=30)
# How long a finished search is offered on the Dashboard and above the articles, and how long one without ideas is.
_OFFERED, _TOLD = timedelta(days=7), timedelta(days=1)
_TEXT, _MOST_PHRASES, _MOST_COVERED, _MOST_IDEAS = 200, 12, 3, 12


def _many(number, one, more=None):
    return f"{number:,} {one if number == 1 else more or one + 's'}"


def _number(value):
    return value if type(value) is int and 0 <= value < 10 ** 9 else None


def _words(value):
    """A short line of text from the worker, or None."""
    text = " ".join(value.split()) if isinstance(value, str) else ""
    return text if 0 < len(text) <= _TEXT and text.isprintable() else None


def _report(run):
    told = (run.result or {}).get(REPORT) if run is not None and isinstance(run.result, dict) else None
    return told if isinstance(told, dict) and told.get("version") == 1 else {}


# ------------------------------------------------------------------ How long it takes, and where it is

def usual_seconds():
    """The time in which one of four and three of four of the newest searches were done, known or assumed."""
    known = cache.get("idea-search:usual-seconds")
    if known is None:
        from workflow_runs.models import ContentFactoryRunStep
        steps = ContentFactoryRunStep.objects.filter(
            step_key="finalize", status="completed", completed_at__isnull=False, run__workflow="auto_discovery",
            run__run_request__settlement_policy=POLICY, run__created_at__gte=timezone.now() - _LATELY)
        times = [(done - began).total_seconds() for began, done in
                 steps.order_by("-completed_at").values_list("run__created_at", "completed_at")[:_NEWEST]]
        times = [took for took in times if 0 < took < _HELD_FOR_HOURS]
        known = list(_USUAL)
        if len(times) >= _ENOUGH:
            first, _, third = quantiles(times, n=4, method="inclusive")
            known = [round(first), round(third)]
        cache.set("idea-search:usual-seconds", known, _HOUR)
    return tuple(known)


def usual_minutes():
    """The same in whole minutes, for "Usually done in 1 to 3 minutes"."""
    first, third = usual_seconds()
    low = max(1, int(first // 60))
    return low, max(low + 1, math.ceil(third / 60))


def _usually():
    low, high = usual_minutes()
    return f"Usually done in {low} to {high} minutes."


def _at(run):
    """Which of the lines is under way. The search says so itself, or its step does."""
    stage = _report(run).get("stage")
    return _STAGES.index(stage) if stage in _STAGES else _STEPS.get(run.current_step, 0)


def receipt_fields(run, *, now):
    """What a search is doing and how long it still takes, in the receipt that older versions of the apps show too."""
    if run is None or run.status not in _ACTIVE:
        return {}
    left = usual_seconds()[1] - (now - run.created_at).total_seconds()
    return {"phase": LINES[_at(run)][1], **({"etaSeconds": math.ceil(left)} if left > 0 else {})}


def _counts(report):
    """What the search counted so far, for the line that it belongs to."""
    articles, found, used = (_number(report.get(key)) for key in ("articles", "found", "used"))
    return {
        "articles": None if articles is None else "none yet" if not articles else "the one you have" if articles == 1
        else f"all {articles:,}",
        "searches": None if found is None else f"{_many(found, 'search', 'searches')} found",
        "used": None if used is None or found is None else f"{used:,} of {found:,}" if used
        else "none of them" if found > 1 else "none",
        "ideas": None,
    }


def _lines(run, *, waited):
    """The four things that happen to a search. Only what is done has a tick, and only with a number that is known."""
    at, counts = _at(run) if run is not None else 0, _counts(_report(run))
    now = "Starting now" if run is None else f"{_many(int(waited.total_seconds() // 60), 'minute')} so far" \
        if waited > _LONGER else "Now"
    return [{"id": name, "state": "done" if index < at else "now" if index == at else "next",
             "text": done if index < at else doing, "count": counts[name] if index < at else now if index == at else None}
            for index, (name, doing, done) in enumerate(LINES)]


def _phrases(report):
    """A few of the searches that were found, and what became of each: found, left out, or one of the best."""
    shown = []
    for row in report.get("phrases") if isinstance(report.get("phrases"), list) else ():
        text = _words(row.get("text")) if isinstance(row, dict) else None
        if text and len(shown) < _MOST_PHRASES:
            fate = row.get("fate")
            shown.append({"text": text, "searches": _number(row.get("searches")),
                          "fate": fate if fate in ("out", "best") else "found"})
    return shown


# ------------------------------------------------------------------ The ideas

def _measured(row):
    return (row.get("observation") or {}).get("kind") == "estimate"


def _found(row):
    """Whether the search found this. A suggestion without a number that only repeats what we knew before it isn't."""
    return _measured(row) or row["origin"] in DISCOVERY_ORIGINS


_PASSED = "You passed on this one"
_NOTES = {"dismissed": _PASSED, "skipped": _PASSED, "cooldown": _PASSED, "in_progress": "Being written now",
          "already_covered": "Already written"}


def _ideas(org, run, rows):
    """The ideas of one search as posters. What Roo calls the best is the first one that can still be picked."""
    rows = [row for row in rows if row["reason"] != "out_of_scope"]
    options = {str(option.get("keyword") or "").strip(): option for option in _options(run.result) or ()
               if isinstance(option, dict)}
    taken = [row for row in rows if row["reason"] == "already_covered" and row["covered"]]
    behind = dict(zip((id(row) for row in taken), articles_behind(org, [row["covered"].record for row in taken])
                      if taken else ()))
    best = next((row["candidateId"] for row in rows if row["selectableNow"] and _measured(row)), None)
    shown = []
    for row in rows:
        metrics = topic_metric_payload(options.get(row["query"]) or {})
        months = [int(each["search_volume"]) for each in metrics["monthlySearches"] if "search_volume" in each]
        months = months if _measured(row) and len(months) > 1 else []
        shown.append({
            **{key: row[key] for key in ("runId", "candidateId", "resultRevision", "title", "query")},
            "searches": row["observation"]["value"] if _measured(row) else None, "months": months,
            "growth": growth_words(metrics) if months else None, "competition": competition_words(row.get("difficulty")),
            "best": row["candidateId"] == best, "selectableNow": row["selectableNow"],
            "note": None if row["selectableNow"] else _NOTES.get(row["reason"], _PASSED),
            "undo": row["reason"] == "dismissed", "article": behind.get(id(row)),
        })
    return shown


def _covered(org, rows):
    """The searches that an article of theirs already answers, each article once, the most searched first."""
    taken = [row for row in rows if row["reason"] == "already_covered" and row["covered"]]
    pairs = [{"query": row["query"], "searches": row["observation"]["value"] if _measured(row) else None, **article}
             for row, article in zip(taken, articles_behind(org, [row["covered"].record for row in taken]) if taken else ())
             if article]
    once = {}
    for pair in sorted(pairs, key=lambda pair: -(pair["searches"] or 0)):
        once.setdefault((pair["kind"], pair["id"], pair["title"]), pair)
    return list(once.values())[:_MOST_COVERED]


def _answered(covered, *, named=False):
    """That articles of theirs answer it already. That people search for it is only said with a number that shows it."""
    names = [f"“{pair['title']}”" for pair in covered[:2]] if named else []
    articles = " ".join(("article" if len(covered) == 1 else "articles", *filter(None, [" and ".join(names)])))
    answer = f"your {articles} already {'answers' if len(covered) == 1 else 'answer'}"
    return f"People do search for this, and {answer} them." if any(pair["searches"] for pair in covered) else \
        f"{answer[0].upper()}{answer[1:]} this."


# ------------------------------------------------------------------ One search

def asked_about(request):
    """The founder's own words, or the name of the theme they chose. None when Roo was to suggest something."""
    for key in ("custom_topic_keyword", "custom_topic_title", "content_island_name"):
        if text := _words(str(request.get(key) or "")[:_TEXT]):
            return text
    return None


def _in(request):
    country = (request.get("reviewed_research") or {}).get("country") if isinstance(
        request.get("reviewed_research"), dict) else None
    return f" in {_COUNTRIES[country]}" if country in _COUNTRIES else ""


def _cost(receipt):
    """What became of the price, in one sentence. None while the search runs, or when somebody else ordered it."""
    if receipt is None:
        return None
    price, settlement = receipt["price"], receipt["settlement"]
    if not price:
        return "This search was free."
    points = _many(price, "point")
    verb = "is" if price == 1 else "are"
    return {"refunded": f"Your {points} {verb} back.", "refund_pending": f"Your {points} {verb} on the way back.",
            "pending": f"Your {points} {verb} on the way back."}.get(settlement, f"This search cost {points}.")


def _title_and_text(state, *, asked, own, place, ideas, covered, run, receipt, waited):
    """The one heading of the page and the sentence under it."""
    about = f"“{asked}”" if asked else ""
    if state == "looking":
        if waited > _LONGER:
            return "Roo is still looking", "This one takes longer than usual. There’s no need to start again."
        return "Roo is looking for ideas", f"{f'About {about}.' if about else 'Ideas that fit your startup.'} {_usually()}"
    if state == "ready":
        one = sum(idea["selectableNow"] for idea in ideas) == 1
        if own:
            closest = f"This is the closest thing people{place} search for." if one else \
                f"These are the closest things people{place} search for."
            return "Pick an idea", f"You wrote {about}. {closest}"
        these = f"People{place} search for {'this' if one else 'these'}"
        return "Pick an idea", f"About {about}. {these}." if about else \
            f"{these}, and you haven’t written about {'it' if one else 'them'} yet."
    if state == "used":
        return "You’ve been through these ideas", "You wrote about them or passed on them. Roo can look for new ones."
    if state == "covered":
        if own:
            return "You’ve already written about this", f"{_answered(covered)} A second one would compete with your own."
        return ("You’ve already written about these", "Your articles already cover everything Roo found. "
                "Try it with an idea of your own.")
    if state == "unsearched":
        if own:
            return ("People don’t search for this yet", f"Roo found no searches for {about}{place}. "
                    "It can still make a good article.")
        return ("Roo found nothing this time", "There were no searches that fit what we know about your startup. "
                "Try it with an idea of your own.")
    if state == "nothing":
        found = _number(_report(run).get("found"))
        return ("Nothing that fits this time", f"Roo found {_many(found, 'search', 'searches') if found else 'searches'}, but "
                f"{'it doesn’t fit' if found == 1 else 'none of them fits'} your readers. Try other words.")
    if state == "closed":
        return "This search is closed", "It was made for an earlier version of your website details. Start a new one."
    if state == "stopped":
        return "This search was stopped", "You can start it again whenever you like."
    why = _AWAY.get(run_stop_code(run.result) if run is not None else "", "Something went wrong on our side.")
    paid = None if receipt is None else _cost(receipt) if receipt["price"] else "You paid nothing."
    return "We couldn’t find ideas this time", " ".join(filter(None, (why, paid, "Your idea is saved." if own else None)))


def _state(run, receipt, opened, ideas, covered):
    """What the page is about. Ideas to pick come first, then the reason why there are none."""
    given = receipt["state"] if receipt else None
    if run is None:
        return {"failed": "failed", "stopped": "stopped"}.get(given, "looking")
    if opened["state"] == "retired":
        return "closed"
    if run.status == "cancelled":
        return "stopped"
    if opened["state"] in _ACTIVE:
        return "looking"
    if opened["state"] == "unresolved":
        return "looking" if timezone.now() - run.updated_at < _NEVER_READABLE else "failed"
    why = run_stop_code(run.result)
    if run.status not in DELIVERED and not opened["delivery"] and why not in _FOUND_NOTHING:
        return "failed" if why or timezone.now() - run.updated_at > _WHY_FOLLOWS else "looking"
    rows = {row["candidateId"]: row for row in opened["results"]}
    real = [idea for idea in ideas if _found(rows[idea["candidateId"]])]
    if any(idea["selectableNow"] for idea in real):
        return "ready"
    if any(idea["note"] in (_PASSED, _NOTES["in_progress"]) for idea in real):
        return "used"
    if any(rows[idea["candidateId"]].get("selectableAtDelivery") for idea in real):
        return "used"
    if covered:
        return "covered"
    return "nothing" if _number(_report(run).get("found")) else "unsearched"


def _own_order(context, user, run_id):
    """This founder's order of a search, which says what it cost them. None for one of a colleague or an older one."""
    from .reviewed_lifecycle import _scope
    return _scope(context, user).filter(run_id=run_id, payload__reviewed_order_v1__product="research").first()


def _page(context, user, config, *, row=None, run_id=None):
    from .reviewed_lifecycle import _receipt, _resolve_run
    if row is None:
        row = _own_order(context, user, run_id)
    receipt = _receipt(context, user, row, config) if row is not None else None
    if row is not None and run_id is None:
        run = _resolve_run(context, row)
        run_id = run.run_id if run else None
    opened = open_run(context, run_id, left_out=True) if run_id else None
    if opened is None and row is None:
        return None
    run = opened["run"] if opened else None
    request = (run.run_request if run else row.payload["request"]) or {}
    org, now = context.organization, timezone.now()
    waited = now - (row.created_at if row is not None else run.created_at)
    ideas = _ideas(org, run, opened["results"]) if opened else []
    covered = _covered(org, [*opened["results"], *opened["leftOut"]]) if opened else []
    state = _state(run, receipt, opened, ideas, covered)
    asked, own = asked_about(request), bool(_words(str(request.get("custom_topic_keyword") or "")[:_TEXT]))
    title, text = _title_and_text(state, asked=asked, own=own and bool(asked), place=_in(request), ideas=ideas,
                                  covered=covered, run=run, receipt=receipt, waited=waited)
    looking, over = state == "looking", state not in ("looking", "ready")
    return {
        "requestId": receipt["clientRequestId"] if receipt else None, "runId": run.run_id if run else None,
        "briefId": receipt["briefId"] if receipt else None, "state": "stopped" if state == "closed" else state,
        "asked": asked, "title": title, "text": text,
        "lines": _lines(run, waited=waited) if looking else [], "phrases": _phrases(_report(run)) if looking else [],
        "ideas": ideas if state in ("ready", "used") else [], "covered": covered if state in ("ready", "covered") else [],
        "cost": _cost(receipt) if over and state != "failed" else None,
        "foundAt": None if looking or run is None else run.updated_at.isoformat(),
    }


def search_page(context, user, *, row=None, run_id=None):
    """Everything that the page of one search shows, by the founder's own order or by its run. None if it isn't theirs."""
    with open_briefs(context, user) as scope:
        current = scope._context
        if current.role != "owner" or row is not None and row.payload["reviewed_order_v1"]["product"] != "research":
            return None
        return _page(current, user, scope._config, row=row, run_id=run_id)


# ------------------------------------------------------------------ Every idea that waits, and the searches under way

def waiting_ideas(context, user):
    """The ideas of all searches that can still be picked, the newest first and each only once."""
    with open_briefs(context, user) as scope:
        current = scope._context
        org, config = current.organization, research_config(current.organization)
        if current.role != "owner" or research_paused(config):
            return []
        now, groups = timezone.now(), {True: [], False: []}
        for run in delivered_runs(org, config).order_by("-created_at", "-pk")[:_MOST_IDEAS * 2]:
            if (run.run_request or {}).get("island_research_brief"):
                continue
            for place, row in enumerate(delivered_rows(run, now=now) or ()):
                groups[topic_research_by_founder(run)].append({**row, "run": run, "place": place})
        rows = [row for asked, some in groups.items() for row in _availability(org, some, now=now, asked=asked)
                if row["selectableNow"] and _found(row)]
        rows.sort(key=lambda row: (-row["run"].created_at.timestamp(), row["place"]))
        once = {}
        for row in rows:
            once.setdefault(topic_identity(row), row)
        return [{**_ideas(org, row["run"], [row])[0], "best": False, "foundAt": row["run"].created_at.isoformat()}
                for row in list(once.values())[:_MOST_IDEAS]]


def _entry(page, *, at):
    """One strip on the Dashboard and above the articles: what Roo is doing, or that the ideas are there."""
    ready = sum(idea["selectableNow"] for idea in page["ideas"])
    if page["state"] == "looking":
        state, title, button = "looking", "Roo is looking for ideas", "Watch"
    elif page["state"] == "ready":
        state, title = "ready", f"{_many(ready, 'idea')} {'is' if ready == 1 else 'are'} ready"
        button = "See it" if ready == 1 else "Pick one"
    else:
        state, title, button = "nothing", page["title"], "See why"
    return {"requestId": page["requestId"], "runId": page["runId"], "state": state, "title": title,
            "text": page["asked"] or "Ideas that fit your startup", "button": button, "count": ready or None,
            "at": at.isoformat()}


def under_way(context, user, *, config=None):
    """The searches that run now, and the newest one that is done while it still waits for the founder.

    One is done with when an idea of it was taken, a newer one started, or some days went by.
    """
    from .discovery_handoff import selection_started
    from .reviewed_lifecycle import ORDER
    org, now = context.organization, timezone.now()
    config = config or research_config(org)
    if getattr(context, "role", "owner") != "owner" or research_paused(config):
        return []
    runs = current_research_runs(_runs(org), config).filter(
        run_request__settlement_policy=POLICY, created_at__gte=now - _OFFERED).order_by("-created_at", "-pk")
    entries = []
    for run in runs[:5]:
        active = run.status in _ACTIVE
        if not active and (entries or now - run.updated_at > (_OFFERED if run.status in DELIVERED else _TOLD)):
            break
        # Before the worker took it over, a run is only known by the founder's own order.
        row = ContentFactoryDispatchOutbox.objects.filter(
            organization=org, client_request_id=(run.run_request or {}).get("client_request_id") or "-").first()
        mine = row if row is not None and (row.payload.get(ORDER) or {}).get("user_id") == user.pk else None
        page = _page(context, user, config, row=mine, run_id=None if mine else run.run_id)
        if page is None or page["state"] in ("used", "stopped"):
            break
        if page["state"] not in ("looking", "ready") and now - run.updated_at > _TOLD:
            break
        if page["state"] == "ready" and (selection_started(run) or _ordered_from(org, run)):
            break
        entries.append(_entry(page, at=run.updated_at))
        if not active:
            break
    return entries


def _ordered_from(org, run):
    """Whether an article was ordered from one of the ideas of this search."""
    return ContentFactoryDispatchOutbox.objects.filter(
        organization=org, payload__reviewed_order_v1__versions__article__selection__runId=run.run_id,
    ).exclude(state__in=("failed", "cancelled")).exists()


def offered(run, candidates):
    """Which of these candidates of a finished search its page offers, in the order of the page.

    None of them when the search found nothing by itself: its page says so, and then nobody is asked to pick.
    """
    rows = {row["candidateId"]: row for row in delivered_rows(run, now=timezone.now()) or ()
            if row.get("inScope") is not False and row.get("reason") != "out_of_scope"}
    places = {candidate_id: place for place, candidate_id in enumerate(rows)}
    here = sorted((each for each in candidates if each.get("id") in rows), key=lambda each: places[each["id"]])
    return here if any(_found(rows[each["id"]]) for each in here) else []


def topics_to_tell(org, run):
    """The ideas of a finished search for the message about it, with the numbers of its page and Roo's pick first."""
    from founder_tools.services import FounderCompanyContext
    opened = open_run(FounderCompanyContext(profile=None, company=None, organization=org), run.run_id)
    options = {str(option.get("keyword") or "").strip(): option for option in _options(run.result) or ()
               if isinstance(option, dict)}
    ideas = [idea for idea in _ideas(org, run, opened["results"] if opened else ()) if idea["selectableNow"]]
    return [{**options.get(idea["query"], {}), "id": idea["candidateId"], "title": idea["title"], "keyword": idea["query"],
             "display_title": None, "suggested_title": None, "volume": idea["searches"], "volume_display": None,
             "volume_status": "unavailable" if idea["searches"] is None else "available",
             **({} if idea["months"] else {"monthly_searches": [], "velocity_data": None, "velocity": None})}
            for idea in sorted(ideas, key=lambda idea: not idea["best"])]


def ended_without_ideas(config, *, now):
    """The newest search when it ended without an idea to pick, and what its founder is told: (run, (subject, body, button)).

    None while it runs, when it has ideas or the founder stopped it, and once it is over for a day.
    """
    from django.contrib.auth import get_user_model
    from founder_tools.models import VibeRaisingCompany
    from founder_tools.services import FounderCompanyContext
    from .reviewed_lifecycle import ORDER
    org = config.organization
    if research_paused(config):
        return None
    run = current_research_runs(_runs(org), config).filter(
        run_request__settlement_policy=POLICY).order_by("-created_at", "-pk").first()
    if run is None or run.status in _ACTIVE or now - run.updated_at > _TOLD:
        return None
    row = ContentFactoryDispatchOutbox.objects.filter(
        organization=org, client_request_id=(run.run_request or {}).get("client_request_id") or "-").first()
    order = (row.payload.get(ORDER) or {}) if row is not None else {}
    user = get_user_model().objects.filter(pk=order.get("user_id")).first()
    company = VibeRaisingCompany.objects.select_related("profile").filter(
        pk=order.get("company_id"), organization=org).first()
    if user is None or company is None:
        return None
    page = _page(FounderCompanyContext(profile=company.profile, company=company, organization=org), user, config, row=row)
    if page["state"] == "failed":
        return run, (page["title"], page["text"], "See what you can do")
    if page["state"] not in ("covered", "unsearched", "nothing"):
        return None
    about, text = f" about “{page['asked']}”" if page["asked"] else "", page["text"]
    if page["state"] == "covered":
        text = _answered(page["covered"], named=True)
    return run, (f"No new ideas{about} this time", " ".join(filter(None, (text, page["cost"]))), "See what you can do")


# ------------------------------------------------------------------ What the next search costs

_BLOCKED = {
    "paused": "Finding ideas is paused right now. You can still write your own idea.",
    "address": "Roo needs your website address to see what you’ve written.",
    "review": "Your website details changed. Check them first, so that Roo looks for the right ideas.",
    "member": "Only founders can find ideas. You can write your own.",
}


def offer(context, user, *, blocked=None, suggests=True):
    """The price on the button for each number of ideas, and what is missing. Reading it reserves nothing.

    ``suggests`` says whether Roo can look without a topic, from what it knows about the startup.
    """
    from .reviewed_orders import _balance
    org = context.organization
    free = grants.topic_batch_free(org, user)
    floor = billing.get_content_factory_ai_agent_required_points(org.domain)
    prices = {count: 0 if free and count <= grants.FREE_TOPIC_BATCH_MAX
              else billing.get_content_factory_research_cost_points(org.domain, count) for count in range(1, 9)}
    available = _balance(user) if any(prices.values()) else None
    choices = []
    for count, price in prices.items():
        needed = price + floor if price else 0
        short = None
        if price and available < needed:
            short = f"Finding {_many(count, 'idea')} costs {_many(price, 'point')}. You have {available:,}." if \
                available < price or not floor else (f"Finding {_many(count, 'idea')} costs {_many(price, 'point')}, and you "
                                                     f"need {needed:,} in your account to start. You have {available:,}.")
        choices.append({"count": count, "points": price, "text": _many(price, "point") if price else "Free", "short": short})
    return {"blocked": {"kind": blocked, "text": _BLOCKED[blocked]} if blocked else None, "suggests": suggests,
            "choices": choices, "usually": "Finding ideas takes {} to {} minutes.".format(*usual_minutes())}
