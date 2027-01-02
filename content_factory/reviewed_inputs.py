"""Freeze the inputs the founder reviewed. These helpers never save profile defaults."""

from copy import deepcopy
import hashlib
import json
from urllib.parse import urlsplit

from . import article_briefs as briefs
from .article_briefs import BriefError
from .article_voice import VOICE_KEY, article_voice_for_dispatch
from .authors import author_profile_for_renderer, normalize_authors, resolve_default_author
from .editorial_catalog import catalog_payload, discovery_audience_context
from .editorial_default_brief import default_start_brief, startup_country_and_name
from .editorial_first_audience import ACCEPTANCE_CRITERIA
from .research_delivery import POLICY, reviewed_discovery_inputs
from .reviewed_article import writer_fields


def digest(value):
    """Stable identity of a bounded internal JSON value, including deliberate blanks."""
    try:
        data = json.dumps(value, sort_keys=True, separators=(",", ":"), allow_nan=False).encode()
    except (ValueError, TypeError, RecursionError):
        raise BriefError(400, "invalid_order", "Check the review details.") from None
    return hashlib.sha256(data).hexdigest()


def _version(value):
    # Existing authors, site and research fields lack a single revision counter.
    # Use a positive, JS-safe version for display and bind the full input in the quote.
    return int(digest(value)[:13], 16) or 1


def _catalog(strategy):
    try:
        return catalog_payload(strategy)
    except ValueError:
        raise BriefError(409, "catalog_unavailable", "Reload your customer profiles and offers.") from None


def _profile(session):
    from startup_updates.models import StartupProfile
    from .content_first_article import first_profile_state
    org, config = session._context.organization, session._config
    details = session.rows(StartupProfile.objects).filter(organization=org).first()
    saved = first_profile_state(config)
    connection = config.website_connection if config else None
    if connection and connection.organization_id != org.pk:
        raise BriefError(409, "site_changed", "Review the website for this startup.")
    profile = {
        "companyContext": (getattr(config, "company_context", None) or
                           getattr(details, "short_description", "") or ""),
        "seedKeywords": org.seed_keywords,
        "competitors": org.competitors,
        "excludedCompetitors": saved.get("excludedCompetitors", []),
    }
    from importlib import import_module
    try:
        website = import_module(".website_research", __package__)
    except ModuleNotFoundError as error:
        if error.name != f"{__package__}.website_research":
            raise
        website = None
    review = website.current(org, config) if website else saved.get("websiteResearch")
    if review:
        snapshot = website.snapshot(org, config) if website else {}
        approved = snapshot.get("accepted_profile", {})
        profile = {
            "companyContext": approved.get("company_context", ""),
            "seedKeywords": approved.get("seed_keywords", []),
            "competitors": approved.get("competitors", []),
            "excludedCompetitors": approved.get("excluded_competitors", []),
            "websiteRevision": snapshot.get("accepted_profile_revision"),
            "address": approved.get("public_url", ""),
            "blocked": not approved or bool(review.get("requiresConfirmation")),
        }
    version = _version([profile, session.company_name, getattr(details, "target_audience", ""),
                        getattr(details, "problem_solved", "")])
    site = _version([org.domain, profile.get("address"), saved.get("siteProfile"), connection and [
        str(connection.pk), connection.generation, connection.configuration_version, connection.site_url]])
    return {**profile, "acceptedProfileRevision": version, "siteRevision": site}


def _authors(session):
    authors = normalize_authors(getattr(session._config, "authors", None))
    if not authors:
        authors = [{"id": "startup", "name": session.company_name}]
    return authors


def _author_ref(author):
    return {"id": author["id"], "name": author["name"], "version": _version(author)}


def _voice(strategy):
    profile = article_voice_for_dispatch(strategy)
    if profile is None:
        if strategy.get(VOICE_KEY) is not None:
            raise BriefError(409, "voice_unavailable", "Check the saved article voice before continuing.")
        return None, None
    preset = profile.get("preset") or "custom"
    return {"id": preset, "version": profile.get("version") or _version(profile),
            "label": preset.replace("_", " ").capitalize()}, profile


def _reader_ref(audience):
    text = " ".join((audience.get("description") or audience["reader_task"]).split())
    return {"mode": "approved", "id": audience["id"], "version": audience["version"], "description": text}


def brief_defaults(session, *, profile=None):
    """Offer only local, already approved defaults. A suggestion never approves a profile."""
    country, company = startup_country_and_name(session._context)
    if profile is None:
        profile = _profile(session)
    author = resolve_default_author(_authors(session), getattr(session._config, "default_author_id", ""))
    market = {"country": country, "language": "en"}
    result = {"author": _author_ref(author), "voice": _voice(session.strategy)[0],
              "articleMarket": market, "researchMarket": dict(market),
              "acceptedProfileRevision": profile["acceptedProfileRevision"], "siteRevision": profile["siteRevision"]}
    catalog = _catalog(session.strategy)
    start = default_start_brief(session.strategy, country=country, startup_name=company)
    if start.brief:
        selected = next(a for a in catalog["audience_options"] if a["id"] == start.audience_id)
        reader = _reader_ref(selected)
        if 3 <= len(reader["description"]) <= 280:
            result["reader"] = reader
            if start.brief["conversion_intent"] == "offer":
                offer = next(o for o in catalog["cta_options"] if o["id"] == start.brief["offer_id"])
                result["ending"] = {"mode": "offer", "id": offer["id"], "version": offer["version"],
                                    "label": offer["button_text"], "url": offer["button_href"]}
            else:
                result["ending"] = {"mode": "none", "reason": start.brief["no_offer_reason"]}
    return result


def _require_open_topic(org, fields, *, anyway):
    """Refuse a topic that an article of this startup covers, and name that article.

    An old skip doesn't count: whoever reviews a draft asks for it. ``anyway`` is the founder's own "Write it anyway"
    under the article they were shown. Only the same article being written right now still stands in its way.
    """
    from .topic_coverage import AT_WORK, match_at_work, match_covered_topic
    topic = {"keyword": fields["target_keyword"], "title": fields["topic"]}
    match = (match_at_work(org, **topic) if anyway
             else match_covered_topic(organization=org, **topic, order="", skips=False))
    if match is None:
        return
    from .reviewed_library import articles_behind
    at_work = match.reason == AT_WORK
    raise BriefError(
        409, "topic_covered",
        "An article about this is being written now." if at_work else "One of your articles already covers this.",
        atWork=at_work, article=None if at_work else articles_behind(org, [match.record])[0])


def _article_fields(session, review, profile, *, check_coverage=True, anyway=False):
    from .portable_drafts import PORTABLE_CONSENT
    author = next((item for item in _authors(session) if review["author"] == _author_ref(item)), None)
    if not author:
        raise BriefError(409, "author_changed", "Choose a current byline before ordering.")
    voice, voice_profile = _voice(session.strategy)
    if voice != review["voice"]:
        raise BriefError(409, "voice_changed", "Review the current article voice before ordering.")
    reader = review["reader"]
    if reader["mode"] == "approved":
        task = next(a["reader_task"] for a in _catalog(session.strategy)["audience_options"] if a["id"] == reader["id"])
    else:
        task = f'Help {reader["description"]} understand {review["reviewTitle"]}.'
    fields = writer_fields(
        review, strategy=session.strategy, reader_task=task,
        distinct_contribution=f'Practical guidance from {session.company_name} on {review["reviewTitle"]}',
        acceptance_criteria=list(ACCEPTANCE_CRITERIA),
    )
    if check_coverage:
        _require_open_topic(session._context.organization, fields, anyway=anyway)
    fields.update(PORTABLE_CONSENT, context=profile["companyContext"], github_repo="",
                  default_author_profile=author_profile_for_renderer(author))
    if voice_profile:
        fields["article_voice"] = voice_profile
    return fields


def _host(value):
    parts = urlsplit(value if "://" in value else "//" + value)
    host = (parts.hostname or "").lower().rstrip(".").removeprefix("www.")
    if not host or parts.username is not None or any(char.isspace() for char in host):
        raise ValueError
    return host


def _validate_lists(inputs):
    if len(inputs["company_context"]) > 50000:
        raise ValueError
    for key in ("seed_keywords", "competitors", "excluded_competitors"):
        if len(inputs[key]) > 100 or any(len(item) > 1000 for item in inputs[key]):
            raise ValueError
    blocked = [_host(item) for item in inputs["excluded_competitors"]]
    inputs["competitors"] = [site for site in inputs["competitors"]
                             if not any(_host(site) == host or _host(site).endswith("." + host) for host in blocked)]
    for site in inputs["competitors"]:
        _host(site)
    if not inputs["seed_keywords"] and not inputs["competitors"]:
        raise BriefError(409, "research_seed_required", "Add a search phrase or competitor before finding ideas.")


def _research_fields(session, review, profile, scope):
    from .custom_islands import resolve_island_discovery_scope
    from .founder_journey_cohort import organization_has_website
    from .research_workspace import RESET_DETAIL, research_paused
    org = session._context.organization
    if session._context.role != "owner":
        raise BriefError(403, "research_not_allowed", "Ask a founder to run this search.")
    if not organization_has_website(org):
        raise BriefError(409, "no_website", "Add your website address before researching topics.")
    if research_paused(session._config):
        raise BriefError(409, "research_paused", RESET_DETAIL)
    market = review["researchMarket"]
    if market and {key: value for key, value in market.items() if value} != scope["market"]:
        raise BriefError(409, "market_changed", "Save your search market before reviewing the price.")
    audience, version, theme = None, None, None
    details = deepcopy(scope)
    try:
        reader = review["reader"]
        if reader and reader["mode"] == "approved":
            version = _catalog(session.strategy)["editorial_catalog_version"]
            audience = discovery_audience_context(session.strategy, {
                "preferred_audience_id": reader["id"], "expected_editorial_catalog_version": version})
        if scope["kind"] == "saved_theme":
            theme = resolve_island_discovery_scope(org, session._config, scope["themeSlug"])
        elif scope["kind"] == "custom":
            details.update(title=review["reviewTitle"] or scope["seed"], context=review["writerNotes"])
        fields = reviewed_discovery_inputs(details, profile=profile, audience=audience, catalog_version=version, theme=theme)
        _validate_lists(fields["reviewed_research"])
    except BriefError:
        raise
    except (TypeError, ValueError):
        raise BriefError(400, "invalid_search", "Check your search, market and saved research settings.") from None
    return {**fields, "settlement_policy": POLICY}


def can_suggest(profile):
    """Whether a search without a topic has something to start from, by the rule that the order is checked against."""
    try:
        fields = reviewed_discovery_inputs(
            {"kind": "general", "requestedTopicCount": 1, "market": {"country": "AU", "language": "en"}}, profile=profile)
        _validate_lists(fields["reviewed_research"])
    except (BriefError, KeyError, TypeError, ValueError):
        return False
    return True


def validate_scope(product, scope):
    """Refuse extra controls, wrong types, out-of-range counts and conflicting scopes."""
    if product == "article" and scope is None:
        return
    if product == "research" and isinstance(scope, dict):
        kind = scope.get("kind")
        count, market = scope.get("requestedTopicCount"), scope.get("market")
        extras = {"general": set(), "custom": {"seed"}, "saved_theme": {"themeSlug"}}
        if (isinstance(kind, str) and kind in extras and type(count) is int and 1 <= count <= 8
                and set(scope) == {"kind", "requestedTopicCount", "market"} | extras[kind]
                and isinstance(market, dict) and set(market) == {"country", "language"}
                and all(type(value) is str and 1 <= len(value) <= 32 for value in market.values())
                and all(isinstance(scope[key], str) and scope[key].strip() == scope[key]
                        and 1 <= len(scope[key]) <= 1000 and "\x00" not in scope[key] for key in extras[kind])):
            return
    raise BriefError(400, "invalid_scope", "Choose one action and a valid search scope.")


def resolve_inputs(session, brief_id, revision, product, scope, *, anyway=False):
    """Resolve an exact private revision, never sending the stored draft to the worker."""
    from contextlib import nullcontext
    validate_scope(product, scope)
    if product == "article":
        review = briefs.ArticleBriefService(lambda **kwargs: nullcontext(session)).resolve_review(brief_id, revision)
    else:
        row = briefs._lookup(session, brief_id)
        briefs._revision(row, revision)
        briefs._check_reader(session, row.content)
        review = briefs._saved(session, row, review=True)
    profile = _profile(session)
    for field in ("acceptedProfileRevision", "siteRevision"):
        if review[field] is not None and review[field] != profile[field]:
            raise BriefError(409, "profile_changed", "Review the current startup profile and website.")
    if profile.get("blocked"):
        raise BriefError(409, "site_changed", "Review your website details before continuing.")
    if product == "article":
        fields = _article_fields(session, review, profile, anyway=anyway)
    else:
        fields = _research_fields(session, review, profile, scope)
    verified = {key: profile[key] for key in ("acceptedProfileRevision", "siteRevision")}
    if product == "article":
        verified["article"] = {key: deepcopy(review[key]) for key in (
            "reader", "ending", "author", "voice", "articleMarket", "selection")}
    return fields, verified
