"""Bounded wire projection and sparse, deterministic review decisions. No ORM or network."""
import hashlib
import json
import re
from datetime import date, datetime
from urllib.parse import unquote, urlsplit

LIMITS = {"name": 255, "shortDescription": 280, "targetAudience": 2000, "problemSolved": 2000,
          "companyContext": 6000, "seedKeywords": 160, "competitors": 253}
LISTS = {"seedKeywords", "competitors"}
IDENTIFIER = re.compile(r"[a-zA-Z0-9_.:-]{1,96}")
HOST = re.compile(r"(?:[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z][a-z0-9-]{1,62}")


def fingerprint(data):
    return hashlib.sha256(json.dumps(data, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


def public_url(value, domain):
    """Keep the case-sensitive path separate from a normalized, same-site claim key."""
    if not isinstance(value, str) or not value.strip() or len(value) > 2048:
        raise ValueError("Enter a public website address.")
    raw = value.strip()
    if "\\" in raw or any(ord(c) < 32 for c in raw):
        raise ValueError("Use a public HTTPS address.")
    parsed = urlsplit(raw if "://" in raw else "https://" + raw)
    host = (parsed.hostname or "").lower().rstrip(".")
    decoded = unquote(parsed.path, errors="strict")
    if (re.search(r"[\x00-\x20\x7f\\]|%(?![0-9a-f]{2})|%(?:2f|5c|25|00|0a|0d)", parsed.path, re.I)
            or "//" in parsed.path or re.search(r"[\x00-\x1f\x7f\\]", decoded)
            or re.search(r"/(?:login|logout|admin|api|auth|account|wp-admin|sign-?in|sign-?out)(?:/|$)", decoded, re.I)
            or parsed.scheme != "https" or parsed.port not in (None, 443) or "@" in parsed.netloc
            or not HOST.fullmatch(host) or len(host) > 253 or host.endswith((".invalid", ".localhost", ".local"))
            or host.removeprefix("www.") != str(domain).lower().rstrip(".").removeprefix("www.")
            or any(piece in (".", "..") for piece in unquote(parsed.path).split("/"))
            or "\\" in unquote(parsed.path)):
        raise ValueError("Use a public HTTPS page on the same website.")
    normalized = f"https://{host}{parsed.path or '/'}"
    if len(normalized) > 2048:
        raise ValueError("Shorten the public website address.")
    return normalized


def valid_id(value):
    return isinstance(value, str) and bool(IDENTIFIER.fullmatch(value))


def allowed_competitors(values, excluded):
    """A rejected domain also rules out its www alias and subdomains."""
    blocked = {host.strip().lower().rstrip(".").removeprefix("www.") for host in excluded}
    allowed = []
    for value in values:
        host = value.strip().lower().rstrip(".").removeprefix("www.")
        if host and not any(host == other or host.endswith("." + other) for other in blocked):
            allowed.append(value)
    return allowed


def _value(field, value, domain):
    if field not in LIMITS or not isinstance(value, str) or not 0 < len(value.strip()) <= LIMITS[field]:
        raise ValueError("Check the length and content of the selected fields.")
    value = value.strip()
    if field == "competitors":
        value = value.lower().removeprefix("www.").rstrip(".")
        if not HOST.fullmatch(value) or value == domain.removeprefix("www."):
            raise ValueError("Add another business's domain.")
    return value


def _text(value, limit):
    return value.strip()[:limit] if isinstance(value, str) else ""


def measurement(metric, phrase, market):
    """Normalize the worker's bounded measurement to the shared client contract."""
    if (not isinstance(metric, dict) or metric.get("phrase") != phrase or not market
            or metric.get("market") != market or metric.get("language") != "en"
            or type(metric.get("value")) is not int or not 0 <= metric["value"] <= 10**12):
        return None
    source = (metric.get("kind"), metric.get("provider"), metric.get("metric"))
    if source == ("observed", "Google Search Console", "impressions"):
        name = "impressions"
    elif source == ("estimated", "DataForSEO", "estimatedMonthlySearches"):
        name = "estimated_monthly_searches"
    else:
        return None
    try:
        start, end = _text(metric.get("window"), 50).split("/")
        when = _text(metric.get("collectedAt"), 48)
        fetched = datetime.fromisoformat(when)
        if not fetched.tzinfo or not date.fromisoformat(start) <= date.fromisoformat(end) <= fetched.date():
            return None
    except ValueError:
        return None
    return dict(kind=source[0], provider=source[1], metric=name, value=metric["value"], phrase=phrase,
                language="en", market=market, period=[start, end], retrievedAt=when)


def project(result, domain, excluded, *, address=None, market=None):
    """Allowlist evidence. Never pass a raw crawl, arbitrary link, ranking default or prompt."""
    sources, suggestions = {}, {}
    if not isinstance(result, dict) or result.get("schemaVersion") != 1:
        return [], []
    for row in (result.get("sources") if isinstance(result.get("sources"), list) else [])[:12]:
        if not isinstance(row, dict) or not valid_id(key := row.get("id")) or key in sources:
            continue
        try:
            url = public_url(row.get("url"), domain)
        except ValueError:
            continue
        if address:
            root = unquote(urlsplit(address).path).rstrip("/")
            path = unquote(urlsplit(url).path)
            if path != root and not path.startswith(root + "/"):
                continue
        try:
            read_at = datetime.fromisoformat(_text(row.get("readAt"), 48))
        except ValueError:
            continue
        if not read_at.tzinfo:
            continue
        sources[key] = dict(id=key, url=url, title=_text(row.get("title"), 200),
                            readAt=_text(row.get("readAt"), 48), passage=_text(row.get("passage"), 400))
    for row in (result.get("suggestions") if isinstance(result.get("suggestions"), list) else [])[:48]:
        if not isinstance(row, dict) or not valid_id(key := row.get("id")) or key in suggestions:
            continue
        field, origin = row.get("field"), row.get("origin")
        if not isinstance(field, str) or origin not in ("captured", "inferred", "fallback"):
            continue
        try:
            value = _value(field, row.get("value"), domain)
        except ValueError:
            continue
        refs = row.get("sourceIds")
        refs = [r for r in refs[:12] if valid_id(r) and r in sources] if isinstance(refs, list) else []
        if origin == "captured" and not refs:
            continue
        if field == "competitors" and (not allowed_competitors([value], excluded) or row.get("type", "direct") != "direct"):
            continue
        entry = dict(id=key, field=field, value=value, origin=origin, sourceIds=refs, metric=None,
                     reason=_text(row.get("reason"), 240), evidenceStatus=_text(row.get("evidenceStatus"), 32))
        if row.get("type") in ("direct", "phrase", "profile"):
            entry["type"] = row["type"]
        if field == "seedKeywords":
            entry["metric"] = measurement(row.get("metric"), value, market)
        suggestions[key] = entry
    return list(sources.values()), list(suggestions.values())


def merge(review, saved, body):
    """Return only deliberately changed fields. Resolve IDs and evidence on the server."""
    if not isinstance(body, dict) or not valid_id(body.get("operationId")):
        raise ValueError("Use a unique save identifier.")
    decisions = body.get("decisions", [])
    additions, remove = body.get("additions", {}), body.get("remove", {})
    if (not isinstance(decisions, list) or len(decisions) > 48
            or not isinstance(additions, dict) or not set(additions) <= LIMITS.keys()
            or not isinstance(remove, dict) or not set(remove) <= LISTS):
        raise ValueError("Check your selections.")
    candidates = {row["id"]: row for row in review.get("suggestions", [])}
    choices = {row["id"]: row for row in review.get("decisions", [])}
    excluded = set(review.get("excludedCompetitors", []))
    patch, seen = {}, set()
    domain = review["domain"]

    def items(field):
        return patch.setdefault(field, list(saved.get(field) or []))

    def add(field, value):
        if field not in LISTS and field in patch:
            raise ValueError("Choose only one value for each profile field.")
        if value == "" and field in ("targetAudience", "companyContext", "problemSolved"):
            patch[field] = ""
            return value
        value = _value(field, value, domain)
        if field in LISTS:
            if value.casefold() not in {s.casefold() for s in items(field)}:
                items(field).append(value)
            if field == "competitors":
                excluded.discard(value)
        else:
            patch[field] = value
        return value

    def discard(field, value):
        patch[field] = [s for s in items(field) if s.casefold() != value.casefold()]
        if field == "competitors":
            excluded.add(value.lower().removeprefix("www."))

    for field, values in remove.items():
        if not isinstance(values, list) or len(values) > 64:
            raise ValueError("Select the saved items to remove.")
        for value in values:
            if not isinstance(value, str) or value not in saved.get(field, []):
                raise ValueError("Check the saved item before removing it.")
            discard(field, value)
    for choice in decisions:
        if not isinstance(choice, dict) or not valid_id(key := choice.get("id")) or key not in candidates or key in seen:
            raise ValueError("Check the suggestion before saving.")
        seen.add(key)
        field, value = candidates[key]["field"], candidates[key]["value"]
        action = choice.get("action")
        prior = choices.get(key) or {}
        if field in LISTS and action in ("edit", "accept", "clear"):
            # Replace only the value this decision actually saved. A teammate
            # may have removed it or saved an unrelated manual entry since.
            previous = prior.get("value") if prior.get("action") == "edit" else value
            replacement = (choice.get("value") if action == "edit" else value)
            if action == "clear":
                discard(field, previous)
            elif (prior.get("action") in ("accept", "edit") and previous in saved.get(field, [])
                  and previous != _value(field, replacement, domain)):
                discard(field, previous)
        choices[key] = {"id": key, "action": action}
        if action == "edit":
            edited = add(field, choice.get("value"))
            choices[key]["value"] = edited
            if field == "competitors" and edited != value and value not in items(field):
                excluded.add(value)
        elif action == "accept":
            add(field, value)
        elif action == "clear":
            if field in LISTS:
                continue
            if field in ("name", "shortDescription") or field in patch:
                raise ValueError("Keep the startup's name and one sentence.")
            patch[field] = ""
        elif action in ("dismiss", "unsure"):
            if field == "competitors":
                if action == "dismiss" and value not in saved.get(field, []):
                    excluded.add(value)
                elif action == "unsure":
                    excluded.discard(value)
        else:
            raise ValueError("Choose a supported action.")
    for field, value in additions.items():
        if field in LISTS:
            if not isinstance(value, list) or len(value) > 64:
                raise ValueError("Enter a list of suggestions.")
            if not value:
                for prior in list(items(field)):
                    discard(field, prior)
            for item in value:
                add(field, item)
        else:
            add(field, value)
    if len(excluded) > 256 or any(len(patch.get(k, [])) > 64 for k in LISTS):
        raise ValueError("Save fewer terms or businesses.")
    return patch, list(choices.values()), sorted(excluded)
