"""Pure delivery rules for a reviewed, one-off search. No billing, scheduling or provider access."""

from copy import deepcopy
from datetime import date, datetime
import re
import unicodedata


DELIVERY_KEY = "research_delivery_v1"
POLICY = "manual_topic_v1"
VERSION = 1
DISCOVERY_ORIGINS = ("discovery", "seed", "suggestion", "related", "ai_question", "expansion", "competitor")


def _text(value):
    return value.strip() if isinstance(value, str) else ""


def _market_key(market):
    if not isinstance(market, dict) or not all(_text(market.get(key)) for key in ("country", "language")):
        return None
    return tuple(_text(market.get(key)).casefold() for key in ("country", "language", "region", "city"))


def _singular(word):
    if len(word) < 4 or word == "news" or word.endswith(("ss", "us", "is")):
        return word
    if word.endswith("ies") and len(word) > 4:
        return word[:-3] + "y"
    return word[:-1] if word.endswith("s") else word


def topic_identity(item, *, market=None):
    """A display and novelty key. Never use it to look up measurements or replace a saved ID."""
    observation = item.get("observation")
    place = _market_key(item.get("market") or (
        observation.get("market") if isinstance(observation, dict) else None
    ) or market)
    text = _text(item.get("query")) or _text(item.get("keyword")) or _text(item.get("title"))
    text = unicodedata.normalize("NFC", text.casefold())
    words = re.findall(r"[^\W_]+|[→←]", text)
    if words[:2] in (["how", "to"], ["where", "to"]) and len(words) > 2:
        words = words[2:]
    # A shared headline cannot erase a distinct keyword. Preserve route
    # order, single-letter grades and Unicode.
    if ((not place or place[1] == "en") and not {"to", "from", "→", "←"}.intersection(words[1:])
            and "->" not in text and "<-" not in text):
        parts = set()
        for index, word in enumerate(words):
            if word == "ai":
                parts.update(("artificial", "intelligence"))
            elif word == "rental" and "hire" in _text(item.get("title")).casefold().split():
                parts.add("hire")
            elif word not in {"how", "the", "in", "for", "of", "an"} and (word != "a" or index == len(words) - 1):
                parts.add(_singular(word))
        words = sorted(parts)
    return (place, _text(item.get("readerId")), tuple(words) or (text,))


def visible_results(results, *, selected_id=None):
    """Prefer a saved ID among equivalents. The unfiltered list remains the lookup pool."""
    choices = {}
    for row in results:
        key = topic_identity(row)
        if key not in choices or row["candidateId"] == selected_id or (
            choices[key]["candidateId"] != selected_id
            and (row.get("selectableNow") is True, row.get("qualifiesAtDelivery") is True)
            > (choices[key].get("selectableNow") is True, choices[key].get("qualifiesAtDelivery") is True)
        ):
            choices[key] = row
    return list(choices.values())


def _observation(row, *, delivered_at):
    raw = row.get("observation")
    missing = {"kind": "unavailable", "reportedByProvider": False, "value": None}
    if not isinstance(raw, dict):
        return {**missing, "reason": "provider_unavailable"}
    if raw.get("query", row["query"]) != row["query"]:
        return {**missing, "reason": "query_changed"}
    if raw.get("kind") == "unavailable":
        return {**missing, **{k: raw[k] for k in ("checkedAt", "market", "reason") if k in raw}}
    if (raw.get("kind") != "estimate" or raw.get("reportedByProvider") is not True
            or raw.get("metric") != "estimated_monthly_searches" or not _text(raw.get("provider"))
            or type(raw.get("value")) is not int or raw["value"] < 0 or not _market_key(raw.get("market"))):
        return {**missing, "reason": "unverified_measurement"}
    try:
        checked = datetime.fromisoformat(raw["checkedAt"])
        if checked.tzinfo is None or checked > delivered_at:
            raise ValueError
        # A direct monthly estimate can be returned without a history series.
        # Keep its period null instead of inventing the last calendar month.
        period = raw.get("period")
        if period is not None and not (
            date.fromisoformat(period["start"]) <= date.fromisoformat(period["end"]) <= checked.date()
        ):
            raise ValueError
    except (ValueError, KeyError, TypeError):
        return {**missing, "reason": "invalid_period"}
    return {k: raw[k] for k in (
        "kind", "reportedByProvider", "provider", "metric", "value", "period", "market", "checkedAt", "freshness",
    ) if k in raw}


def unresolved(run_id, requested):
    """No durable terminal evidence. This cannot release a grant or authorise a return."""
    return {"version": VERSION, "runId": run_id, "results": [], "delivery": {
        "state": "unresolved", "requested": requested, "qualifying": None,
        "policy": POLICY, "classificationFrozen": False,
    }}


def classify_delivery(*, run_id, scope, results, classified_at, previous_results=()):
    """Classify trusted scoped results once, independently of any later choices or feedback.

    Pass None when delivery is uncertain. An explicit [] is a confirmed empty
    delivery. The caller supplies the reviewed market and the full set of prior
    delivered choices, never a compact dashboard page or a client-supplied count.
    """
    requested = scope.get("requestedTopicCount")
    market = scope.get("market")
    if (scope.get("kind") not in ("general", "custom", "saved_theme") or not _market_key(market)
            or type(requested) is not int or not 1 <= requested <= 8):
        raise ValueError("Use the accepted scope of a manual topic search.")
    if (not isinstance(results, list) or len(results) > requested or not _text(run_id)
            or not isinstance(classified_at, datetime) or classified_at.tzinfo is None):
        return unresolved(run_id, requested)
    rows = []
    seen_ids = set()
    prior = {topic_identity(item, market=market) for item in previous_results} if results else set()
    for row in results:
        if (not isinstance(row, dict) or row.get("runId") != run_id or not _text(row.get("candidateId"))
                or row["candidateId"] in seen_ids or not _text(row.get("query")) or not _text(row.get("title"))
                or type(row.get("resultRevision")) is not int or row["resultRevision"] < 1
                or type(row.get("selectableAtDelivery")) is not bool):
            return unresolved(run_id, requested)
        seen_ids.add(row["candidateId"])
        obs = _observation(row, delivered_at=classified_at)
        if obs["kind"] == "unavailable":
            obs.setdefault("market", deepcopy(market))
            obs.setdefault("reason", "provider_unavailable")
        key = topic_identity(row, market=market)
        if row.get("inScope", True) is not True or _market_key(row.get("market", market)) != _market_key(market):
            reason = "out_of_scope"
        elif not row["selectableAtDelivery"]:
            reason = "unavailable_at_delivery"
        elif row.get("origin") == "carryover" or key in prior:
            reason = "previously_delivered"
        elif row.get("origin") not in DISCOVERY_ORIGINS or obs["kind"] != "estimate":
            reason = "suggestion_without_evidence"
        elif _market_key(obs["market"]) != _market_key(market):
            reason = "wrong_market"
        elif obs.get("freshness") != "current":
            reason = "stale_observation"
        elif scope.get("period") is not None and scope["period"] != obs.get("period"):
            reason = "wrong_period"
        else:
            reason = "reported_zero" if obs["value"] == 0 else "new_in_scope"
        rows.append({
            **{k: row[k] for k in (
                "runId", "candidateId", "resultRevision", "query", "title", "origin", "selectableAtDelivery", "readerId",
            ) if k in row},
            "observation": deepcopy(obs), "difficulty": row.get("difficulty"),
            "qualifiesAtDelivery": reason in ("reported_zero", "new_in_scope"), "reason": reason,
        })
    # An earlier unmeasured suggestion cannot hide a measured equivalent.
    seen = set()
    for row in sorted(rows, key=lambda item: not item["qualifiesAtDelivery"]):
        key = topic_identity(row, market=market)
        if key in seen:
            row.update(qualifiesAtDelivery=False, reason="duplicate")
        seen.add(key)
    qualifying = sum(row["qualifiesAtDelivery"] for row in rows)
    suggestions = sum(row["reason"] == "suggestion_without_evidence" for row in rows)
    carryovers = sum(row["reason"] == "previously_delivered" for row in rows)
    if qualifying:
        state = "complete" if qualifying == requested else "partial"
    else:
        state = "suggestions_only" if suggestions else "empty"
    return {"version": VERSION, "runId": run_id, "results": rows, "delivery": {
        "state": state, "requested": requested, "qualifying": qualifying, "suggestions": suggestions,
        "carryovers": carryovers, "classifiedAt": classified_at.isoformat(), "policy": POLICY,
        "classificationFrozen": True,
    }}


def settlement_action(delivery, *, free_attempt=None):
    """Return the decision only. Settlement still requires the original charge or grant and an idempotent ledger."""
    if not isinstance(delivery, dict) or delivery.get("policy") != POLICY or delivery.get("classificationFrozen") is not True:
        return "pending"
    count = delivery.get("qualifying")
    requested = delivery.get("requested")
    state = delivery.get("state")
    if (type(count) is not int or type(requested) is not int or not 1 <= requested <= 8 or not 0 <= count <= requested
            or (count == 0 and state not in ("empty", "suggestions_only"))
            or (count > 0 and state != ("complete" if count == requested else "partial"))):
        return "pending"
    if free_attempt is None:
        return "retained" if count else "refund_pending"
    if type(free_attempt) is not int or free_attempt < 1 or requested > 4:
        raise ValueError("Use the original free grant attempt.")
    # The free search is used up by the first one that finds something new. Until then it stays free.
    return "consumed" if count else "rerun_available"


def reviewed_discovery_inputs(scope, *, profile, audience=None, catalog_version=None, theme=None):
    """Project approved inputs onto the discovery request without falling back to saved defaults.

    Pass the accepted profile revision and a previously authorised audience.
    A saved theme must come from resolve_island_discovery_scope. New-theme
    exploration has its own dispatch, tariff and evidence rules.
    """
    kind = scope.get("kind")
    count = scope.get("requestedTopicCount")
    market = scope.get("market")
    if (kind not in ("general", "custom", "saved_theme") or type(count) is not int or not 1 <= count <= 8
            or not _market_key(market) or market["language"] != "en" or market.get("region") or market.get("city")
            or market["country"] not in ("AU", "CA", "GB", "IE", "IN", "NZ", "SG", "US")):
        raise ValueError("Choose a supported topic search, count and market.")
    for field in ("acceptedProfileRevision", "siteRevision"):
        if type(profile.get(field)) is not int or profile[field] < 1:
            raise ValueError("Use the accepted profile and site revisions.")
    for field in ("seedKeywords", "competitors", "excludedCompetitors"):
        items = profile.get(field, [])
        if not isinstance(items, list) or not all(_text(value) for value in items):
            raise ValueError("Check the accepted research lists.")
    excluded = list(profile.get("excludedCompetitors", []))
    blocked = {item.strip().casefold() for item in excluded}
    seeds = list(profile.get("seedKeywords", []))
    competitors = [item for item in profile.get("competitors", []) if item.strip().casefold() not in blocked]
    context = _text(profile.get("companyContext"))
    payload = {"requested_topic_count": count}
    if kind == "custom":
        if not _text(scope.get("seed")) or theme is not None:
            raise ValueError("Use the reviewed custom seed.")
        seeds, competitors, context = [scope["seed"]], [], ""
        payload.update(custom_topic_title=scope.get("title") or scope["seed"],
                       custom_topic_keyword=scope["seed"], custom_topic_context=scope.get("context", ""))
    elif kind == "saved_theme":
        if (not theme or not _text(theme.get("keyword")) or not _text(scope.get("themeSlug"))
                or theme.get("slug", scope["themeSlug"]) != scope["themeSlug"]):
            raise ValueError("Resolve the reviewed theme within this startup.")
        seeds, competitors, context = [theme["keyword"]], [], ""
        payload.update(content_island_slug=scope["themeSlug"], content_island_name=theme["name"],
                       content_island_keyword=theme["keyword"], content_island_context=theme.get("context", ""))
    elif theme is not None or scope.get("seed"):
        raise ValueError("Choose a single search scope.")
    if audience is not None:
        if type(catalog_version) is not int or catalog_version < 0 or not _text(audience.get("id")):
            raise ValueError("Use the reviewed customer profile and catalogue version.")
        payload.update(research_audience=deepcopy(audience), preferred_audience_id=audience["id"],
                       expected_editorial_catalog_version=catalog_version)
    payload["reviewed_research"] = {
        "version": 1, "accepted_profile_revision": profile["acceptedProfileRevision"],
        "site_revision": profile["siteRevision"], "company_context": context, "seed_keywords": seeds,
        "competitors": competitors, "excluded_competitors": excluded,
        "country": market["country"], "language": market["language"],
    }
    return payload
