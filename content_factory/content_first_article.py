"""P1.6 and P1.7: the "Your first article" card and its one-press start (IF-P1-09).

The card always has a topic and, once the founder has given a one-line
description, an audience. One press then saves the
founder's edits, approves the audience (decision 1: the press is the owner's
approval) and, when the website has a call to action on its own domain, an
offer for it, builds the editorial brief, and starts a copy-ready
(``content_only``) article on the free first-article entitlement.

Nothing here dispatches work on a read: the card only reads the catalogue,
the profile, the free topic batch already researched and the entitlement.

Behind ``ARTICLES_FIRST_ARTICLE_CARD_ENABLED`` (else the views return 404).
Error bodies use ``detail`` and ``reason`` only.
"""
from __future__ import annotations

import hashlib
import logging
import math
import re
import secrets
from contextlib import contextmanager
from urllib.parse import urlsplit

from django.conf import settings
from django.core.cache import cache
from django.db import transaction

from . import founder_journey_cohort as cohorts, startup_words

logger = logging.getLogger(__name__)

VERSION = 1
TOPIC_COUNT = 3
CUSTOM_TOPIC_MIN, CUSTOM_TOPIC_MAX = 3, 160
AUDIENCE_MIN, AUDIENCE_MAX = 3, 280
INFERRED_AUDIENCE_MAX = 80
NAME_MAX = 255
ONE_LINER_MAX = 280
OWN_WORDS_MAX = 2000
EXISTING_POSTS_IN_BRIEF = 5
FREE_LABEL = "Write my first article · free"
PAID_LABEL = "Write an article · {price} points"
REQUEST_ID_PREFIX = "first-article:"
PRESS_LOCK_PREFIX = "first-article-press:"
PRESS_LOCK_SECONDS = 120
SKIPPED_TOPIC_STATUSES = frozenset({"written", "in_progress", "skipped", "declined"})

DETAIL_IN_PROGRESS = "Your article is already being written."
DETAIL_DAILY_CAP = "Free first articles are busy today. Please try again tomorrow."
DETAIL_NOT_AVAILABLE = "This isn't available for your startup yet."
DETAIL_INVALID_TOPIC = "Choose a topic or write your own in 3 to 160 characters."
DETAIL_INVALID_AUDIENCE = "Describe your customer in a short sentence."
DETAIL_INVALID_PROFILE = "Check your startup's name and one-line description."
DETAIL_SWITCH_UNAVAILABLE = "You can't switch topics right now."
DETAIL_OWNER_ONLY = "Only the startup owner can do this."
DETAIL_AUDIENCE_BY_OWNER = "Only the startup owner can add an audience. Choose one of the saved ones."
DETAIL_NEXT_STEP_BY_OWNER = ("This audience needs a next step, and only the startup owner can add one. Choose another "
                             "audience, or ask the owner.")
DETAIL_WEBSITE_NOT_CONNECTED = ("Connect your website on GitHub and set up your articles page first. "
                                "Your first article is on us once it's connected.")


class FirstArticleRefusal(Exception):
    """A founder-safe refusal: ``detail`` (a sentence), ``reason`` (closed enum) and the HTTP status.

    ``exactly`` is a finer reason from ``founder_article_errors``, for its words. The phone knows only the closed ones.
    """

    def __init__(self, status, detail, reason, exactly=""):
        super().__init__(detail)
        self.status, self.detail, self.reason, self.exactly = status, detail, reason, exactly

    def body(self) -> dict:
        """The response body (no registry keys)."""
        return {"detail": self.detail, "reason": self.reason, **({"exactly": self.exactly} if self.exactly else {})}


def card_enabled() -> bool:
    """True when ``ARTICLES_FIRST_ARTICLE_CARD_ENABLED`` is on (code default off)."""
    return bool(getattr(settings, "ARTICLES_FIRST_ARTICLE_CARD_ENABLED", False))


def applies(organization, config=None) -> bool:
    """The card, start and switch-topic apply: the flag is on."""
    return organization is not None and card_enabled()


def _mapping(value):
    return value if isinstance(value, dict) else {}


def _clean(value, limit) -> str:
    return " ".join(str(value or "").split())[:limit].strip()


def _https(value):
    text = str(value or "").strip()
    return text if text.startswith("https://") and len(text) <= 2048 else None


# ---------------------------------------------------------------------------
# Profile


def _strategy(config) -> dict:
    strategy = getattr(config, "pillar_strategy", None)
    return strategy if isinstance(strategy, dict) else {}


def first_profile_state(config) -> dict:
    """``pillar_strategy["founder_first_profile"]`` read as JSON (written by be-profile)."""
    return _mapping(_strategy(config).get(cohorts.FIRST_PROFILE_KEY))


def site_profile(config) -> dict:
    """``founder_first_profile.siteProfile``, or {}."""
    return _mapping(first_profile_state(config).get("siteProfile"))


def _startup_profile(organization):
    from startup_updates.models import StartupProfile
    if organization is None or not getattr(organization, "pk", None):
        return None
    return StartupProfile.objects.filter(organization_id=organization.pk).first()


def _author_name(config) -> str | None:
    from .authors import normalize_authors, resolve_default_author
    authors = normalize_authors(getattr(config, "authors", None))
    author = resolve_default_author(authors, getattr(config, "default_author_id", "") or "")
    name = _clean(_mapping(author).get("name"), 160)
    return name or None


def profile_facts(company, organization, config) -> dict:
    """Name, one-liner, target audience, logo and author for the card and the journey."""
    from .website_research import current, snapshot
    if current(organization, config):
        profile = snapshot(organization, config).get("accepted_profile", {})
        name = profile.get("name")
        one_liner = profile.get("short_description")
        audience = profile.get("target_audience")
    else:
        profile = _startup_profile(organization)
        name = getattr(company, "name", "") or getattr(organization, "name", "")
        one_liner = getattr(profile, "short_description", "")
        audience = startup_words.people(getattr(profile, "target_audience", ""))
    return {
        "name": _clean(name, NAME_MAX),
        "oneLiner": _clean(one_liner, ONE_LINER_MAX) or None,
        "targetAudience": _clean(audience, AUDIENCE_MAX) or None,
        "logoUrl": _https(getattr(company, "avatar_url", None)),
        "authorName": _author_name(config) if config is not None else None,
    }


def own_words(organization, config=None) -> dict:
    """What the startup is and offers, in the founder's own words, for the writer of an article.

    ``company_context`` is an overview we make later and is empty for a new
    founder. Without this the writer knew nothing of the startup, and sent the
    readers of its article to other businesses. {} without a description.
    """
    from .seed_backfill import real_name
    from .website_research import current, snapshot
    if current(organization, config):
        reviewed = snapshot(organization, config).get("accepted_profile", {})
        affirmed = set(reviewed.get("affirmed_fields", []))
        if "short_description" not in affirmed or not reviewed["short_description"]:
            return {}
        return {("description" if field == "short_description" else field): _clean(reviewed[field], OWN_WORDS_MAX)
                for field in ("name", "short_description", "problem_solved", "target_audience") if field in affirmed}
    profile = _startup_profile(organization)
    description = _clean(getattr(profile, "short_description", ""), OWN_WORDS_MAX)
    if not description:
        return {}
    domain = getattr(organization, "domain", "")
    return {
        "name": real_name(getattr(config, "brand_name", ""), domain) or real_name(organization.name, domain),
        "description": description,
        "problem_solved": _clean(profile.problem_solved, OWN_WORDS_MAX),
        "target_audience": _clean(startup_words.people(profile.target_audience), OWN_WORDS_MAX),
    }


# ---------------------------------------------------------------------------
# Audience


def _cut_at_word(text, limit) -> str:
    text = text.strip()
    if len(text) <= limit:
        return text
    cut = text[:limit + 1].rsplit(" ", 1)[0].strip()
    return cut or text[:limit].strip()


def infer_audience(one_liner, name="") -> str | None:
    """The audience a one-line description implies, as :func:`startup_words.audience` finds it.

    Whom it says the startup is for (at most 80 characters, cut at a word
    boundary), else "People who need {what it offers}". None without a
    one-liner.
    """
    found = startup_words.audience(_clean(one_liner, ONE_LINER_MAX), _clean(name, NAME_MAX))
    if not found:
        return None
    return _cut_at_word(found, AUDIENCE_MAX if found.startswith(startup_words.NEED) else INFERRED_AUDIENCE_MAX)


def _catalog(config):
    from .editorial_catalog import review_payload
    try:
        return review_payload(getattr(config, "pillar_strategy", None))
    except ValueError:
        return None


def _audience_payload(item, status):
    from .editorial_first_audience import shown_name
    return {"id": item.get("id"), "name": _clean(shown_name(item), 160) or _clean(item.get("description"), 80),
            "description": _clean(item.get("description"), 2000), "status": status}


def audience_for(organization, config, facts) -> dict | None:
    """The card's audience: approved, then draft, then ``targetAudience``, then inferred.

    Never None when the profile has a one-line description. None only with no
    audience at all and no description (the journey's ``describe_customer``).
    """
    catalog = _catalog(config)
    options = (catalog or {}).get("audience_options") or []
    if first_profile_state(config).get("websiteResearch"):
        # An older catalogue entry cannot stand in for a corrected or held reader.
        reader = (facts or {}).get("targetAudience")
        options = [item for item in options if reader and item.get("description") == reader]
    approved = [item for item in options if item.get("status") == "approved"]
    if approved:
        chosen = next((item for item in approved if item.get("allow_no_offer")), approved[0])
        return _audience_payload(chosen, "approved")
    drafts = [item for item in options if item.get("status") == "draft"]
    if drafts:
        preferred = first_profile_state(config).get("draftAudienceId")
        chosen = next((item for item in drafts if item.get("id") == preferred), drafts[0])
        return _audience_payload(chosen, "draft")
    facts = facts or {}
    if facts.get("targetAudience") and len(facts["targetAudience"]) >= AUDIENCE_MIN:
        description = facts["targetAudience"]
        return {"id": None, "name": startup_words.who(description), "description": description, "status": "draft"}
    inferred = infer_audience(facts.get("oneLiner"), facts.get("name"))
    if inferred:
        return {"id": None, "name": _cut_at_word(inferred, 80), "description": inferred, "status": "inferred"}
    return None


# ---------------------------------------------------------------------------
# Call to action


def _bare_domain(domain) -> str:
    domain = str(domain or "").strip().lower().rstrip(".")
    return domain[4:] if domain.startswith("www.") else domain


def call_to_action(organization, config) -> dict | None:
    """The site's primary call to action when its URL is https on the org's domain or a subdomain."""
    if not cohorts.organization_has_website(organization):
        return None
    cta = _mapping(site_profile(config).get("primaryCallToAction"))
    label, url = _clean(cta.get("label"), 120), _https(cta.get("url"))
    if not label or not url:
        return None
    try:
        parts = urlsplit(url)
    except ValueError:
        return None
    host = (parts.hostname or "").lower().rstrip(".")
    domain = _bare_domain(organization.domain)
    if parts.username or parts.password or not domain or not (host == domain or host.endswith("." + domain)):
        return None
    return {"label": label, "url": url}



def approved_card_action(organization, config, audience, country):
    """In a private first draft, only show a previously approved offer to its approved audience."""
    cta = call_to_action(organization, config)
    from .article_profile_intake import KEY as intake_key
    intake = _mapping(_strategy(config).get(intake_key))
    intake_audience = bool(audience and audience.get("id") and intake.get("draftAudienceId") == audience["id"])
    if not cta or not intake_audience:
        return cta
    if not audience or audience.get("status") != "approved":
        return None
    catalog = _catalog(config)
    if not catalog:
        return None
    for offer in catalog["cta_options"]:
        if (offer.get("status") == "approved" and offer.get("button_href") == cta["url"]
                and audience.get("id") in offer.get("audience_ids", []) and country in offer.get("countries", [])):
            return {"url": offer["button_href"], "label": offer["button_text"]}
    return None


# ---------------------------------------------------------------------------
# Topics


def normalise_title(value) -> str:
    """Lowercase with every non-alphanumeric removed (the existing-post match)."""
    return re.sub(r"[^a-z0-9]+", "", str(value or "").lower())


def slugify(value) -> str:
    """Lowercase words joined by hyphens (the existing-post slug match and offer ids)."""
    return re.sub(r"[^a-z0-9]+", "-", str(value or "").lower()).strip("-")


def existing_posts(config) -> list[dict]:
    """``siteProfile.existingPosts`` as ``[{url, title}]``."""
    posts = site_profile(config).get("existingPosts")
    return [item for item in posts if isinstance(item, dict)] if isinstance(posts, list) else []


def _post_keys(config):
    titles, slugs = set(), set()
    for post in existing_posts(config):
        if normalise_title(post.get("title")):
            titles.add(normalise_title(post.get("title")))
        try:
            path = urlsplit(str(post.get("url") or "")).path
        except ValueError:
            path = ""
        segment = slugify(path.rstrip("/").rsplit("/", 1)[-1])
        if segment:
            slugs.add(segment)
    return titles, slugs


def repeats_existing_post(title, config) -> bool:
    """True when a topic's normalised title or slug matches a post the site already has."""
    titles, slugs = _post_keys(config)
    return normalise_title(title) in titles or slugify(title) in slugs


def _usable_audience(audience) -> str:
    """The audience as a noun phrase for a title: never the "People who need …" inference."""
    description = _clean((audience or {}).get("description"), AUDIENCE_MAX).rstrip(" .")
    if not description or description.startswith((startup_words.NEED, startup_words.WANT)):
        return ""
    return startup_words.lower_first(startup_words.who(description))


def description_titles(facts, audience) -> list[str]:
    """Three grammatical titles from the one-liner, else from the audience, else from the name."""
    facts = facts or {}
    phrase = startup_words.phrase(_clean(facts.get("oneLiner"), ONE_LINER_MAX), _clean(facts.get("name"), 80))
    if phrase is not None:
        kind, text = phrase
        who = startup_words.helped(text) if kind == "action" else None
        if who:                                        # What the readers do, not what the startup does for them.
            people, does = who
            return [f"How {people} can {does}", f"Common mistakes {people} make when they try to {does}",
                    f"Common questions from {people} about how to {does}, answered"]
        templates = {
            "action": ("How to {text}", "Common mistakes to avoid when you {text}", "Common questions about how to {text}, answered"),
            "noun": ("A beginner's guide to {text}", "Common mistakes to avoid with {text}",
                     "Questions to ask before choosing {text}"),
        }[kind]
        return [template.format(text=text) for template in templates]
    name = _clean(facts.get("name"), 80) or "your startup"
    audience_text = _usable_audience(audience)
    if audience_text:
        return [f"A practical guide for {audience_text}", f"Common questions from {audience_text}, answered",
                f"What {audience_text} should know about {name}"]
    return [f"{name}: a beginner's guide", f"Common questions about {name}, answered", f"How {name} works"]


def description_topics(facts, audience) -> list[dict]:
    """Three deterministic titles from the name, one-liner and audience (``source: description``).

    Used when no researched topic exists, also when discovery is off. Ids are
    stable for the same inputs.
    """
    topics = []
    for index, raw in enumerate(description_titles(facts, audience)):
        title = _cut_at_word(raw[:1].upper() + raw[1:], CUSTOM_TOPIC_MAX)
        digest = hashlib.sha256(f"{index}|{title}".encode()).hexdigest()[:16]
        topics.append({"id": f"description:{digest}", "title": title, "source": "description"})
    return topics


def _number(value, default=0):
    """A number of a researched candidate, which may be saved as text; the default for anything else."""
    if type(value) is str and len(value) <= 32:
        try:
            value = float(value)
        except ValueError:
            return default
    return value if type(value) in {int, float} and math.isfinite(value) and value >= 0 else default


def research_topics(organization, config) -> list[dict]:
    """Uncovered researched candidates (the free topic batch), best first. Never dispatches anything."""
    if not cohorts.organization_has_website(organization):
        return []
    try:
        from .vibe_marketing_views import _topic_selection_candidate_pool
        pool = _topic_selection_candidate_pool(organization, config)
    except Exception:
        logger.warning("first_article_card_topics_unavailable org=%s", organization.pk, exc_info=True)
        return []
    eligible = []
    for candidate in pool if isinstance(pool, list) else []:
        if not isinstance(candidate, dict):
            continue
        identifier = str(candidate.get("id") or "")
        if not identifier or identifier.startswith("hidden:") or len(identifier) > 512:
            continue
        if (candidate.get("alreadyWritten") or candidate.get("writtenArticle") or candidate.get("coveredTopic")
                or str(candidate.get("status") or "").lower() in SKIPPED_TOPIC_STATUSES):
            continue
        title = _clean(candidate.get("title") or candidate.get("keyword"), 300)
        if not title:
            continue
        eligible.append(({"id": identifier, "title": title, "source": "research",
                          "keyword": _clean(candidate.get("keyword") or title, 300),
                          "sourceRunId": str(candidate.get("sourceRunId") or "")}, candidate))
    eligible.sort(key=lambda pair: (-_number(pair[1].get("opportunityScore")), -_number(pair[1].get("volume")),
                                    pair[0]["title"], pair[0]["id"]))
    return [item for item, _candidate in eligible]


def all_topics(*, organization, config, facts, audience=None) -> list[dict]:
    """Every eligible topic: that of an article to try again, then researched candidates, best first, then the description titles.

    Never repeats an existing post. A press resolves its ``topicId`` against
    this whole list, so a description topic the card showed still resolves
    after the free topic batch lands.
    """
    chosen = []
    for topic in [*research_topics(organization, config), *description_topics(facts, audience)]:
        if repeats_existing_post(topic["title"], config):
            continue
        chosen.append(topic)
    return _asked_before(chosen, organization)


def _asked_before(topics, organization) -> list[dict]:
    """The topics, led by the one of a founder's last article when there is none of it.

    They wanted that one, and most of the time it went wrong on our side. An idea of their own joins the list for it. A
    topic that was itself why there is no article goes to the end.
    """
    from founder_articles import unwritten
    from .founder_journey import latest_article_run
    from .vibe_marketing_views import _article_draft_title_keyword
    run = latest_article_run(organization)
    if run is None or not unwritten.over(run):
        return topics
    title = _cut_at_word(" ".join(_article_draft_title_keyword(run)[0].split()), CUSTOM_TOPIC_MAX)
    selected = _mapping(run.run_request).get("topic_candidate_id")
    if not selected and not normalise_title(title):
        return topics
    theirs = [topic for topic in topics if topic["id"] == selected]
    if not theirs and normalise_title(title):
        theirs = [topic for topic in topics if normalise_title(topic["title"]) == normalise_title(title)]
    others = [topic for topic in topics if topic not in theirs]
    if unwritten.topic_at_fault(run):
        return [*others, *theirs]
    return [*(theirs or [{"id": f"again:{run.run_id}", "title": title, "source": "description"}]), *others]


def topics_for(*, organization, config, facts, audience=None, running=None) -> list[dict]:
    """Up to 3 topics (the first is the card's topic), never repeating an existing post or one of their articles here.

    The article that is being written (``running``) has its own topic on the card, so the others are ones to change to.
    """
    from founder_articles.runs import being_written
    from .topic_coverage import build_topic_coverage_memory, each_topic_once, match_covered_topic
    topics = all_topics(organization=organization, config=config, facts=facts, audience=audience)
    request = _mapping(running.run_request) if running is not None else {}
    selected = request.get("topic_candidate_id")
    by_id = selected and any(topic["id"] == selected for topic in topics)
    now = normalise_title(request.get("topic"))

    def is_running(topic):
        return topic["id"] == selected if by_id else bool(now) and normalise_title(topic["title"]) == now

    # A selected idea can be a lower-ranked variation of another. Put it first before reducing the list.
    if running is not None:
        topics = sorted(topics, key=is_running, reverse=True)
    apart = each_topic_once(topics)[:TOPIC_COUNT]
    if [topic["source"] for topic in apart] == ["research"] * TOPIC_COUNT:
        return _label_choices(apart)                    # Researched topics with an article were left out before.
    written = build_topic_coverage_memory(organization, at_work=being_written(organization))
    left = [topic for topic in topics if topic["source"] == "research" or is_running(topic)
            or not match_covered_topic(keyword=topic["title"], memory=written)]
    return _label_choices(each_topic_once(left)[:TOPIC_COUNT])


def _label_choices(topics: list[dict]) -> list[dict]:
    """Show what distinguishes identically titled choices. Keep the saved titles and selection IDs intact."""
    from collections import Counter

    counts = Counter(topic["title"].casefold() for topic in topics)
    return [{**topic, "title": topic["keyword"]} if counts[topic["title"].casefold()] > 1 and topic.get("keyword")
            else topic for topic in topics]


def first_topic(*, organization, company, config, facts=None) -> dict | None:
    """The card's topic, for the journey headline."""
    facts = facts or profile_facts(company, organization, config)
    topics = topics_for(organization=organization, config=config, facts=facts,
                        audience=audience_for(organization, config, facts))
    return topics[0] if topics else None


def _public_topic(topic) -> dict:
    return {"id": topic["id"], "title": topic["title"], "source": topic["source"]}


# ---------------------------------------------------------------------------
# The card


def requires_connected_website() -> bool:
    """True when ``ARTICLES_FIRST_ARTICLE_REQUIRES_CONNECTED_WEBSITE`` is on (code default off)."""
    return bool(getattr(settings, "ARTICLES_FIRST_ARTICLE_REQUIRES_CONNECTED_WEBSITE", False))


def every_article_needs_a_website() -> bool:
    """The owner's rule of 9 November 2026, for every article, also one paid with points: ``ARTICLES_REQUIRE_CONNECTED_WEBSITE``.

    It has its own setting because the older one is on already, and only asks at the first article.
    """
    return bool(getattr(settings, "ARTICLES_REQUIRE_CONNECTED_WEBSITE", False))


def website_first(config) -> dict | None:
    """What has to happen at a website before any article is written, or None when one can be.

    A website that we get ready can have articles, and so can one from before the new setup.
    """
    if not every_article_needs_a_website():
        return None
    from founder_articles.website import before_writing
    return before_writing(config)


def require_website(config) -> None:
    """Raise a 409 refusal while a website comes first."""
    first = website_first(config)
    if first:
        raise FirstArticleRefusal(409, first["words"], "website_not_connected")


def website_gate_open(organization) -> bool:
    """Whether a first article may be written: the gate is off, or the website is connected.

    A new website can be prepared while the article is written. When the
    every-article rule applies, honour its allowance for older websites here
    too. Their owners still need to prepare the website before publishing.
    """
    from founder_articles import website
    return (not requires_connected_website() or cohorts.has_connected_website(organization)
            or website.connected(organization, include_older=every_article_needs_a_website()))


def require_connected_website(organization) -> None:
    """Raise a 409 refusal while the website is not connected and the gate is on."""
    require_website(_config(organization))
    if not website_gate_open(organization):
        raise FirstArticleRefusal(409, DETAIL_WEBSITE_NOT_CONNECTED, "website_not_connected")


def _in_flight_article_run(organization):
    from .founder_journey import ACTIVE_STATUSES, latest_article_run
    run = latest_article_run(organization)
    return run if run is not None and run.status in ACTIVE_STATUSES else None


def card_payload(context, user, config=None, *, include_profile_intake=False) -> dict:
    """The GET body of IF-P1-09. Reads only; never creates a run or calls Content Factory."""
    from .service_capabilities import project_first_article
    from .activation import first_article_capability
    from .first_article_entitlement import entitlement_state
    from .founder_journey import article_price_and_balance
    organization, company = context.organization, context.company
    config = config if config is not None else (cohorts._config_for(organization) or cohorts._EmptyConfig)
    facts = profile_facts(company, organization, config)
    audience = audience_for(organization, config, facts)
    from .editorial_first_audience import market_of
    running = _in_flight_article_run(organization)
    topics = topics_for(organization=organization, config=config, facts=facts, audience=audience, running=running)
    entitlement = entitlement_state(organization, user, config=config)
    first_article = first_article_capability(entitlement)
    price, balance = article_price_and_balance(organization, user)
    free = bool(first_article["free"])
    available = running is None and first_article["status"] != "in_progress"
    if running is not None:
        # "See progress" opens the article that is being written. A founder who
        # had the free one is on a later article by now.
        first_article["runId"] = running.run_id
        # The ranked pool can move during writing, or omit a custom title.
        # The confirmation must always name the actual original being stopped.
        from django.utils import timezone
        from .founder_journey import switch_topic_admissible, writing_facts
        if (is_first_article_request(running, company)
                and writing_facts(running, None, now=timezone.now())["slow"]
                and switch_topic_admissible(organization, user=user, company=company, run=running, config=config)):
            original = _clean(_mapping(running.run_request).get("topic"), 1000)
            if original:
                same = next((t for t in topics if normalise_title(t["title"]) == normalise_title(original)), None)
                current = {**(same or {"id": "current:" + str(running.pk), "source": "description"}), "title": original}
                topics = [current, *(t for t in topics if t is not same)]
    from .article_profile_intake import intake_hint
    intake = intake_hint(config, facts) if include_profile_intake and _first_article_write_allowed(user, organization, config) else {}
    return project_first_article({
        "version": VERSION,
        "available": available,
        "topic": _public_topic(topics[0]) if topics else None,
        "alternatives": [_public_topic(topic) for topic in topics[1:TOPIC_COUNT]],
        "audience": audience,
        "callToAction": approved_card_action(organization, config, audience, market_of(context)),
        "label": FREE_LABEL if free else PAID_LABEL.format(price=price),
        "free": free,
        "pricePoints": 0 if free else price,
        "balancePoints": balance,
        "profile": {"name": facts["name"], "oneLiner": facts["oneLiner"], "logoUrl": facts["logoUrl"],
                    "authorName": facts["authorName"]},
        "firstArticle": first_article,
        **intake,
        **{"access": {"canStart": _first_article_write_allowed(user, organization, config)}},
    })


def _config(organization):
    from .models import OrganizationContentConfig
    config, _created = OrganizationContentConfig.objects.get_or_create(organization=organization)
    return config


# ---------------------------------------------------------------------------
# The press


def _owner_id(organization):
    from founder_tools.services import organization_owner_user_id
    return organization_owner_user_id(organization)


def _first_article_write_allowed(user, organization, config=None):
    from founder_tools import startup_team
    if not startup_team._valid_user(user) or _owner_id(organization) != user.pk:
        return False
    config = config if config is not None else cohorts._config_for(organization)
    strategy = getattr(config, "pillar_strategy", None)
    strategy = strategy if isinstance(strategy, dict) else {}
    roster = startup_team._roster(config)
    return not (startup_team.KEY in strategy and roster is None or roster and roster.get("frozen"))


def require_owner(user, organization) -> None:
    """Raise a 403 refusal unless ``user`` owns the organisation."""
    if organization is None or _owner_id(organization) != getattr(user, "pk", None):
        raise FirstArticleRefusal(403, DETAIL_OWNER_ONLY, "owner_only")
    if not _first_article_write_allowed(user, organization):
        raise FirstArticleRefusal(403, "This startup is read only.", "not_available")


def _text_field(data, key, low, high, *, reason, detail):
    value = data.get(key)
    if value is None:
        return None
    if not isinstance(value, str) or not low <= len(" ".join(value.split())) <= high:
        raise FirstArticleRefusal(400, detail, reason)
    return " ".join(value.split())


def parse_press(data) -> dict:
    """Validate a start or switch-topic body: exactly one of ``topicId`` and ``customTopic``."""
    data = data if isinstance(data, dict) else {}
    topic_id = data.get("topicId")
    custom = _text_field(data, "customTopic", CUSTOM_TOPIC_MIN, CUSTOM_TOPIC_MAX, reason="invalid_topic",
                         detail=DETAIL_INVALID_TOPIC)
    if topic_id is not None and (not isinstance(topic_id, str) or not topic_id.strip() or len(topic_id) > 512):
        raise FirstArticleRefusal(400, DETAIL_INVALID_TOPIC, "invalid_topic")
    if (topic_id is None) == (custom is None):
        raise FirstArticleRefusal(400, DETAIL_INVALID_TOPIC, "invalid_topic")
    audience = data.get("audience")
    if audience is not None and not isinstance(audience, dict):
        raise FirstArticleRefusal(400, DETAIL_INVALID_AUDIENCE, "invalid_audience")
    audience = audience or {}
    audience_id = audience.get("id")
    if audience_id is not None and (not isinstance(audience_id, str) or not audience_id.strip()):
        raise FirstArticleRefusal(400, DETAIL_INVALID_AUDIENCE, "invalid_audience")
    description = _text_field(audience, "description", AUDIENCE_MIN, AUDIENCE_MAX, reason="invalid_audience",
                              detail=DETAIL_INVALID_AUDIENCE)
    profile = data.get("profile")
    if profile is not None and not isinstance(profile, dict):
        raise FirstArticleRefusal(400, DETAIL_INVALID_PROFILE, "invalid_profile")
    profile = profile or {}
    name = _text_field(profile, "name", 1, NAME_MAX, reason="invalid_profile", detail=DETAIL_INVALID_PROFILE)
    one_liner = _text_field(profile, "oneLiner", 3, ONE_LINER_MAX, reason="invalid_profile",
                            detail=DETAIL_INVALID_PROFILE)
    expected = data.get("expectedCostPoints", data.get("expected_cost_points"))
    return {"topicId": topic_id.strip() if isinstance(topic_id, str) else None, "customTopic": custom,
            "audienceId": audience_id.strip() if isinstance(audience_id, str) else None,
            "audienceDescription": description, "name": name, "oneLiner": one_liner, "expectedCostPoints": expected}


def _resolve_topic(press, topics) -> dict:
    if press["customTopic"]:
        return {"id": None, "title": press["customTopic"], "source": "custom", "keyword": press["customTopic"]}
    topic = next((item for item in topics if item["id"] == press["topicId"]), None)
    if topic is None:
        raise FirstArticleRefusal(400, DETAIL_INVALID_TOPIC, "invalid_topic")
    return topic


def _catalog_audience_with_description(config, description):
    """An approved (else draft) catalogue audience whose description matches, so an unchanged edit reuses it."""
    key = normalise_title(description)
    reviewed = first_profile_state(config).get("websiteResearch")
    options = [entry for entry in ((_catalog(config) or {}).get("audience_options") or [])
               if entry.get("status") in {"approved", "draft"}
               and (entry.get("description") == description if reviewed else normalise_title(entry.get("description")) == key)]
    return next((entry for entry in options if entry["status"] == "approved"), options[0] if options else None)


def _resolve_audience(press, card_audience, config) -> dict:
    """The audience to approve: a catalogue entry by id, a new description, or the card's audience."""
    if press["audienceId"]:
        catalog = _catalog(config) or {}
        item = next((entry for entry in catalog.get("audience_options") or []
                     if entry.get("id") == press["audienceId"] and entry.get("status") in {"approved", "draft"}), None)
        if item is None:
            raise FirstArticleRefusal(400, DETAIL_INVALID_AUDIENCE, "invalid_audience")
        return {**_audience_payload(item, item["status"]), "version": item.get("version")}
    if press["audienceDescription"]:
        same = _catalog_audience_with_description(config, press["audienceDescription"])
        if same is not None:
            return {**_audience_payload(same, same["status"]), "version": same.get("version")}
        return {"id": None, "name": startup_words.who(press["audienceDescription"]),
                "description": press["audienceDescription"], "status": "inferred"}
    if card_audience is None or len(card_audience.get("description") or "") < AUDIENCE_MIN:
        raise FirstArticleRefusal(400, DETAIL_INVALID_AUDIENCE, "invalid_audience")
    if card_audience.get("id"):
        catalog = _catalog(config) or {}
        item = next((entry for entry in catalog.get("audience_options") or []
                     if entry.get("id") == card_audience["id"]), None)
        return {**card_audience, "version": (item or {}).get("version")}
    return dict(card_audience)


def save_profile_edits(company, organization, press) -> list[str]:
    """Save the press's name and one-liner edits (step 1). Returns the fields changed."""
    from startup_updates.models import StartupProfile
    changed = []
    if press["name"] and press["name"] != company.name:
        company.name = press["name"]
        company.save(update_fields=["name", "updated_at"])
        changed.append("name")
    if press["oneLiner"]:
        profile, _created = StartupProfile.objects.get_or_create(organization=organization)
        if profile.short_description != press["oneLiner"]:
            profile.short_description = press["oneLiner"]
            profile.save(update_fields=["short_description", "updated_at"])
            changed.append("oneLiner")
    return changed


def _offer_id(label, taken) -> str:
    base = slugify(label)[:60].strip("-") or "next-step"
    candidate, suffix = base, 2
    while candidate in taken:
        candidate, suffix = f"{base}-{suffix}", suffix + 1
    return candidate


def _new_audience_option(audience, taken) -> dict:
    from .editorial_first_audience import _audience_id, _reader_task
    description = _clean(audience["description"], AUDIENCE_MAX)
    name = _clean(audience.get("name"), 80) or description[:80]
    return {"catalog_schema_version": 2, "id": _audience_id(name, taken), "name": name, "description": description,
            "reader_task": _reader_task(description), "allow_no_offer": True, "status": "draft", "version": 1,
            "approved_by": None, "approved_at": None}


def _offer_brief(strategy, topic_title, audience_id, country) -> dict | None:
    """The brief for this topic, this approved customer and the first approved offer for them, or None."""
    from .editorial_catalog import article_brief_for_catalog, catalog_payload
    catalog = catalog_payload(strategy)
    audience = next((item for item in catalog["audience_options"]
                     if item["status"] == "approved" and item["id"] == audience_id), None)
    offer = next((item for item in catalog["cta_options"]
                  if item["status"] == "approved" and audience_id in item["audience_ids"] and item["countries"]), None)
    if audience is None or offer is None:
        return None
    if country not in offer["countries"]:
        country = "AU" if "AU" in offer["countries"] else sorted(offer["countries"])[0]
    return article_brief_for_catalog(strategy, {"editorial_brief": {
        "audience_id": audience["id"], "audience_version": audience["version"], "reader_task": audience["reader_task"],
        "distinct_contribution": f"Answer {topic_title} with evidence and concrete examples for this reader task.",
        "acceptance_criteria": [audience["reader_task"], *audience.get("constraints", [])[:8]],
        "conversion_intent": "offer", "offer_id": offer["id"], "offer_version": offer["version"], "country": country}})


def _approve_with_offer(context, user, config, audience, cta, *, country, topic_title):
    """One catalogue mutation: activate the audience, then a new offer for the call to action.

    Returns the brief with ``conversion_intent: "offer"``, or None when the
    mutation or the brief is refused (the caller falls back to IF-08).
    """
    from .editorial_catalog import review_payload
    from .editorial_views import mutate_catalog_response
    current = _catalog(config)
    if current is None:
        return None
    audiences = list(current["audience_options"])
    activate = []
    if audience.get("id"):
        item = next((entry for entry in audiences if entry["id"] == audience["id"]), None)
        if item is None:
            return None
        audience_id = item["id"]
        if item["status"] != "approved":
            activate.append({"kind": "audience", "id": audience_id, "version": item["version"]})
    else:
        option = _new_audience_option(audience, {entry["id"] for entry in audiences})
        audiences.append(option)
        audience_id = option["id"]
        activate.append({"kind": "audience", "id": audience_id, "version": 1})
    offers = list(current["cta_options"])
    covered = any(entry["status"] == "approved" and audience_id in entry["audience_ids"]
                  and country in entry["countries"] and entry.get("button_href") == cta["url"] for entry in offers)
    if not covered:
        startup = _clean(getattr(context.company, "name", ""), 80) or "us"
        offer = {"id": _offer_id(cta["label"], {entry["id"] for entry in offers}), "title": cta["label"],
                 "body": f"{cta['label']} with {startup}.", "button_text": cta["label"], "button_href": cta["url"],
                 "status": "draft", "audience_ids": [audience_id], "countries": [country], "version": 1,
                 "approved_by": None, "approved_at": None}
        offers.append(offer)
        activate.append({"kind": "offer", "id": offer["id"], "version": 1})
    if activate:
        response = mutate_catalog_response(
            {"pk": context.organization.pk},
            {"audience_options": audiences, "cta_options": offers,
             "expected_editorial_catalog_version": current["editorial_catalog_version"],
             "activate_entries": activate},
            owner_context=context, owner_user_id=user.pk)
        if response.status_code != 200:
            logger.info("first_article_offer_refused org=%s status=%s", context.organization.pk,
                        response.status_code)
            return None
    config.refresh_from_db()
    try:
        review_payload(_strategy(config))
        return _offer_brief(_strategy(config), topic_title, audience_id, country)
    except ValueError:
        logger.info("first_article_offer_brief_refused org=%s", context.organization.pk)
        return None


def _customer_refused(response):
    """Why a customer was not saved: this person may not save one, or the description is of no use."""
    if response.status_code in (403, 404):
        return FirstArticleRefusal(403, DETAIL_AUDIENCE_BY_OWNER, "audience_by_owner")
    return FirstArticleRefusal(400, DETAIL_INVALID_AUDIENCE, "invalid_audience")


def _approve_without_offer(context, user, config, audience, *, country):
    """P0 IF-08: approve the audience at press time and return its brief, or raise.

    With no approved audience yet this is P0's ``first_audience_response``,
    unchanged. A catalogue audience is activated when it is a draft. A new
    description while another audience is already approved is added and
    approved in one catalogue mutation, so the founder's edit is what the
    article is written for. The brief always names the pressed audience.
    """
    from .editorial_first_audience import _brief as audience_brief, _startup_name, first_audience_response
    from .editorial_views import mutate_catalog_response
    current = _catalog(config)
    if current is None:
        raise FirstArticleRefusal(409, DETAIL_NOT_AVAILABLE, "not_available")
    options = current["audience_options"]
    target_id = audience.get("id")
    if target_id:
        item = next((entry for entry in options if entry["id"] == target_id), None)
        if item is None:
            raise FirstArticleRefusal(400, DETAIL_INVALID_AUDIENCE, "invalid_audience")
        activate = [{"kind": "audience", "id": item["id"], "version": item["version"]}] \
            if item["status"] == "draft" else []
        mutation = {"audience_options": options}
    elif not any(entry["status"] == "approved" for entry in options):
        response = first_audience_response(context, user.pk, {
            "description": _clean(audience["description"], AUDIENCE_MAX),
            "name": _clean(audience.get("name"), 80) or None,
            "expected_editorial_catalog_version": current["editorial_catalog_version"]})
        if response.status_code not in (200, 201):
            raise _customer_refused(response)
        brief = _mapping(response.data).get("editorial_brief")
        if not brief:
            raise FirstArticleRefusal(400, DETAIL_INVALID_AUDIENCE, "invalid_audience")
        config.refresh_from_db()
        return brief
    else:
        option = _new_audience_option(audience, {entry["id"] for entry in options})
        target_id = option["id"]
        activate = [{"kind": "audience", "id": target_id, "version": 1}]
        mutation = {"audience_options": [*options, option]}
    if activate:
        response = mutate_catalog_response(
            {"pk": context.organization.pk},
            {**mutation, "expected_editorial_catalog_version": current["editorial_catalog_version"],
             "activate_entries": activate},
            owner_context=context, owner_user_id=user.pk)
        if response.status_code != 200:
            raise _customer_refused(response)
        config.refresh_from_db()
        current = _catalog(config) or current
    if _allow_without_offer(context, user, config, target_id, country):
        config.refresh_from_db()
        current = _catalog(config) or current
    item = next((entry for entry in current["audience_options"] if entry["id"] == target_id), None)
    if item is None or item["status"] != "approved":
        raise FirstArticleRefusal(400, DETAIL_INVALID_AUDIENCE, "invalid_audience")
    brief = audience_brief(_strategy(config), item, country=country, startup_name=_startup_name(context))
    if not brief:
        raise FirstArticleRefusal(400, DETAIL_INVALID_AUDIENCE, "invalid_audience")
    return brief


def _allow_without_offer(context, user, config, audience_id, country) -> bool:
    """Let articles for this customer end without an offer from now on, when there is none that they could end with.

    A customer from the editor needs a next step, unless the founder ticked that helpful advice is enough. An article for
    one without any was refused after the press, with nothing to press next. The apps say that the article ends without an
    offer, so the press on it is the founder's word that this is fine. False when the customer needs no change.
    """
    from .editorial_views import mutate_catalog_response
    current = _catalog(config)
    audience = next((entry for entry in (current or {}).get("audience_options", [])
                     if entry["id"] == audience_id and entry["status"] == "approved"), None)
    offers = [entry for entry in (current or {}).get("cta_options", [])
              if entry["status"] == "approved" and audience_id in entry["audience_ids"]]
    if audience is None or audience["allow_no_offer"] or any(country in entry["countries"] for entry in offers):
        return False

    def newer(entry, **changes):
        return {**entry, **changes, "version": entry["version"] + 1, "status": "draft", "approved_by": None, "approved_at": None}

    response = mutate_catalog_response(
        {"pk": context.organization.pk},
        {"audience_options": [newer(entry, allow_no_offer=True) if entry is audience else entry
                              for entry in current["audience_options"]],
         # Their offers in other countries stay as they are. The catalogue approves them again together with the customer.
         "cta_options": [newer(entry) if entry in offers else entry for entry in current["cta_options"]],
         "expected_editorial_catalog_version": current["editorial_catalog_version"],
         "activate_entries": [{"kind": "audience", "id": audience_id, "version": audience["version"] + 1}]},
        owner_context=context, owner_user_id=user.pk)
    if response.status_code in (403, 404):
        raise FirstArticleRefusal(403, DETAIL_NEXT_STEP_BY_OWNER, "next_step_by_owner")
    logger.info("article_audience_without_offer org=%s audience=%s status=%s", context.organization.pk, audience_id,
                response.status_code)
    return response.status_code in (200, 409)  # 409: somebody else changed the customers at the same moment.


def with_current_plan(context, user, config, data) -> dict:
    """The request for an article, with a plan that goes with the customers as they are saved now.

    The page that the founder pressed on can be older than the customer: one who was changed since is taken as they are
    now. What else is wrong with a plan, the start says.
    """
    from .editorial_catalog import article_brief_for_catalog, upgrade_superseded_brief
    from .editorial_contract import ArticleEditorialBrief
    from .editorial_default_brief import BRIEF_KEYS, has_brief
    if not has_brief(data) or first_profile_state(config).get("websiteResearch"):
        # For reviewed startups, validate the exact brief at admission.
        # A newer customer must be shown and chosen before it replaces one.
        return data
    for again in (False, True, True):  # For our own change, and for somebody who changes the customers at the same moment.
        if again:
            config.refresh_from_db(fields=["pillar_strategy"])
        try:
            article_brief_for_catalog(_strategy(config), data)
            return data
        except ValueError:
            pass
        try:
            brief = upgrade_superseded_brief(_strategy(config), data)
        except ValueError:
            brief = None
        if brief is not None:
            return {**{key: value for key, value in data.items() if key not in BRIEF_KEYS}, "editorial_brief": brief}
        try:
            plan = ArticleEditorialBrief.model_validate(next(data[key] for key in BRIEF_KEYS if key in data))
        except ValueError:
            return data
        if plan.conversion_intent != "none" or not _allow_without_offer(context, user, config, plan.audience_id, plan.country):
            return data
    return data


def with_described_customer(context, user, config, data) -> dict:
    """The request for an article, with a brief for the customer whom the founder described in it.

    A press on "Write an article" approves that customer, so both come in one request. The apps used to save the customer
    first and to ask for the article after it: who closed the page in between had a customer and no article, and nothing
    said so. A request without a description, or with a brief of its own, stays as it is.
    """
    from .editorial_default_brief import has_brief, startup_country_and_name
    from .startup_words import people
    wanted = data.get("firstAudience", data.get("first_audience"))
    if wanted is None or has_brief(data):
        return data
    description = people(wanted.get("description")) if isinstance(wanted, dict) and isinstance(wanted.get("description"), str) else ""
    description = _text_field({"description": description}, "description", AUDIENCE_MIN, AUDIENCE_MAX, reason="invalid_audience",
                              detail=DETAIL_INVALID_AUDIENCE)
    if not description:
        raise FirstArticleRefusal(400, DETAIL_INVALID_AUDIENCE, "invalid_audience")
    country, _name = startup_country_and_name(context)
    for last in (False, True):
        config.refresh_from_db(fields=["pillar_strategy"])
        audience = _resolve_audience({"audienceId": None, "audienceDescription": description}, None, config)
        try:
            brief = _approve_without_offer(context, user, config, audience, country=country)
        except FirstArticleRefusal as refusal:
            if last or refusal.reason != "invalid_audience":
                raise
            continue  # Somebody else changed the customers at the same moment. Once more, with what they are now.
        return {**{key: value for key, value in data.items() if key not in ("firstAudience", "first_audience")}, "editorial_brief": brief}


def _with_existing_posts(brief, config) -> dict:
    """Add one acceptance line naming up to 5 existing posts, when the brief builder accepts it."""
    from .editorial_catalog import article_brief_for_catalog
    titles = [_clean(post.get("title"), 120) for post in existing_posts(config) if _clean(post.get("title"), 120)]
    if not titles:
        return brief
    line = "Does not repeat these existing posts: " + "; ".join(titles[:EXISTING_POSTS_IN_BRIEF])
    candidate = {**brief, "acceptance_criteria": [*list(brief.get("acceptance_criteria") or []), line]}
    try:
        checked = article_brief_for_catalog(_strategy(config), {"editorial_brief": candidate})
    except ValueError:
        return brief
    return checked or brief


def request_id(company, attempt) -> str:
    """``first-article:{company_id}:{attempt}``, derived server-side."""
    return f"{REQUEST_ID_PREFIX}{company.pk}:{attempt}"


def paid_request_id(company, organization) -> str:
    """``first-article:{company_id}:paid:{n}`` for a paid press, derived server-side.

    ``n`` is one more than this startup's paid card presses that reached the
    dispatch outbox, so two presses racing before either commits share one
    id, one charge idempotency key and one dispatch row, while a press after
    a finished (or refunded) article gets a fresh one.
    """
    from .dispatch_models import ContentFactoryDispatchOutbox
    prefix = f"{REQUEST_ID_PREFIX}{company.pk}:paid:"
    used = ContentFactoryDispatchOutbox.objects.filter(organization_id=organization.pk,
                                                       client_request_id__startswith=prefix).count()
    return f"{prefix}{used + 1}"


def is_first_article_request(run, company) -> bool:
    """True for a run the card started (its server-side ``first-article:{company}:`` request id)."""
    key = str(_mapping(getattr(run, "run_request", None)).get("client_request_id") or "")
    return key.startswith(f"{REQUEST_ID_PREFIX}{company.pk}:")


def started_body(run_id, status, company) -> dict:
    """The 201 (or replay 200) body."""
    return {"runId": run_id, "status": status,
            "redirect": f"/my-startup/runs/{run_id}/writing?company_id={company.pk}"}


@contextmanager
def press_lock(organization):
    """Serialise one startup's presses (start and switch-topic) across workers.

    A second press while one is still between its replay check and its
    dispatch is refused as ``in_progress`` instead of starting (and, for a
    paid article, charging) a second run. A cache outage does not block the
    press: the server-side request ids still collide on the charge key.
    """
    name = f"{PRESS_LOCK_PREFIX}{organization.pk}"
    token = secrets.token_urlsafe(16)
    try:
        acquired = cache.add(name, token, timeout=PRESS_LOCK_SECONDS)
    except Exception:
        logger.warning("first_article_press_lock_unavailable org=%s", organization.pk, exc_info=True)
        acquired = None
    if acquired is False:
        raise FirstArticleRefusal(409, DETAIL_IN_PROGRESS, "in_progress")
    try:
        yield
    finally:
        if acquired:
            try:
                if cache.get(name) == token:
                    cache.delete(name)
            except Exception:
                logger.warning("first_article_press_lock_release_failed org=%s", organization.pk, exc_info=True)


def _replay_or_refuse(context, entitlement):
    """A press while an article is in flight: replay our attempt (200), else 409 in_progress."""
    from workflow_runs.models import ContentFactoryRun
    run = _in_flight_article_run(context.organization)
    if run is None and entitlement.get("status") == "in_progress" and entitlement.get("run_id"):
        run = ContentFactoryRun.objects.filter(organization_id=context.organization.pk,
                                               run_id=entitlement["run_id"]).first()
    if run is not None and is_first_article_request(run, context.company) \
            and run.status not in {"failed", "cancelled", "denied"}:
        return started_body(run.run_id, run.status, context.company)
    if run is not None or entitlement.get("status") == "in_progress":
        raise FirstArticleRefusal(409, DETAIL_IN_PROGRESS, "in_progress")
    return None


def _start_data(topic, brief, *, client_request_id, expected):
    data = {"client_request_id": client_request_id, "expectedCostPoints": expected,
            "delivery_mode": "content_only", "delivery_mode_explicit": True, "delivery_mode_confirmed": True,
            "editorial_brief": brief}
    if topic["source"] == "research":
        data.update(topic_candidate_id=topic["id"], selected_title=topic["title"],
                    target_keyword=topic.get("keyword") or topic["title"], source_run_id=topic.get("sourceRunId") or "")
    else:
        data.update(custom_title=topic["title"], topic=topic["title"], target_keyword=topic["title"])
    return data


def _passthrough(response) -> bool:
    """The charge path's own 402 and 409 bodies (P0 IF-05) pass through unchanged."""
    if response.status_code == 402:
        return True
    marker = str(_mapping(getattr(response, "data", None)).get("code") or "")
    return response.status_code == 409 and marker in {"roo_points_quote_changed", "roo_points_billing_required",
                                                       "company_billing_insufficient_points",
                                                       "INSUFFICIENT_ROO_POINTS"}


def _prepare(context, press, config, *, audience_override=None) -> dict:
    """Resolve the press's topic and audience without side effects (refusals raise)."""
    organization, company = context.organization, context.company
    facts = profile_facts(company, organization, config)
    card_audience = audience_for(organization, config, facts)
    topic = _resolve_topic(press, all_topics(organization=organization, config=config, facts=facts,
                                             audience=card_audience))
    audience = _resolve_audience(audience_override or press, card_audience, config)
    expected = press.get("expectedCostPoints")
    if isinstance(expected, bool) or not isinstance(expected, int):
        expected = None
    from .editorial_first_audience import market_of
    return {"topic": topic, "audience": audience, "expected": expected, "country": market_of(context)}


def _approve(context, user, config, prepared) -> dict:
    """Approve the audience (and the call to action's offer, falling back to IF-08) and return the brief."""
    organization = context.organization
    brief = None
    cta = approved_card_action(organization, config, prepared["audience"], prepared["country"])
    if cta is not None:
        brief = _approve_with_offer(context, user, config, prepared["audience"], cta, country=prepared["country"],
                                    topic_title=prepared["topic"]["title"])
        config.refresh_from_db()
    if brief is None:
        brief = _approve_without_offer(context, user, config, prepared["audience"], country=prepared["country"])
    return _with_existing_posts(brief, config)


def _dispatch(context, user, prepared, brief, entitlement, *, attempt_source, command_data=None):
    """Start the ``content_only`` run on the real charge path. Returns ``(status, body)`` or raises."""
    from content_factory.service_capabilities import require_writable
    require_writable()
    from . import vibe_marketing_views as views
    organization, company = context.organization, context.company
    free = bool(entitlement.get("free"))
    attempt = int(entitlement.get("attempts_used") or 0) + 1
    if command_data is None:
        client_request_id = request_id(company, attempt) if free else paid_request_id(company, organization)
        data = _start_data(prepared["topic"], brief, client_request_id=client_request_id, expected=prepared["expected"])
    else:
        data = command_data
    response = views.start_article_generation(user=user, context=context, data=data)
    if response.status_code == 202:
        body = _mapping(response.data)
        run_id = str(body.get("runId") or body.get("run_id") or "")
        logger.info("founder_first_article_started org=%s run=%s attempt=%s free=%s source=%s", organization.pk,
                    run_id, attempt if free else 0, free, attempt_source)
        return 201, started_body(run_id, body.get("status"), company)
    if _passthrough(response):
        return response.status_code, response.data
    if response.status_code == 400:
        # An article about it is there, or being written: "describe the article you want" is no answer to somebody who did.
        said = str(_mapping(response.data).get("reason") or "")
        raise FirstArticleRefusal(400, DETAIL_INVALID_TOPIC, "invalid_topic", said if said.startswith("topic_") else "")
    logger.info("first_article_start_refused org=%s status=%s source=%s", organization.pk, response.status_code,
                attempt_source)
    if _mapping(response.data).get("reason") == "website_not_connected":
        raise FirstArticleRefusal(409, response.data["detail"], "website_not_connected")
    raise FirstArticleRefusal(409, DETAIL_NOT_AVAILABLE, "not_available")


def start_first_article(context, user, data, *, attempt_source="start", idempotency_key=None):
    """Run the one-press start (IF-P1-09). Returns ``(status, body)``; refusals raise FirstArticleRefusal.

    Order: save profile edits, approve the audience (and the call to action's
    offer, falling back to IF-08), build the brief, derive the request id
    server-side, then start a ``content_only`` run, where the free first
    article is reserved in the same transaction as the dispatch. One press
    per startup at a time (:func:`press_lock`).
    """
    from content_factory.service_capabilities import require_writable
    require_writable()
    from .first_article_entitlement import entitlement_state
    organization, company = context.organization, context.company
    require_owner(user, organization)
    require_connected_website(organization)
    press = parse_press(data)
    if idempotency_key is not None:
        from . import first_article_commands as commands
        def prepare(config, client_key):
            entitlement = entitlement_state(organization, user, config=config)
            replay = _replay_or_refuse(context, entitlement)
            if replay is not None:
                return None, replay
            if entitlement.get('limit') == 'daily_cap':
                raise FirstArticleRefusal(409, DETAIL_DAILY_CAP, 'daily_cap')
            prepared = _prepare(context, press, config)
            save_profile_edits(company, organization, press)
            brief = _approve(context, user, config, prepared)
            return {'data': _start_data(prepared['topic'], brief, client_request_id=client_key,
                expected=prepared['expected']), 'entitlement': entitlement}, None
        claim, replay = commands.claim(context, user, idempotency_key, data, prepare)
        if replay is not None:
            return 200, replay
        result = None
        try:
            payload = claim[1]['payload']
            with commands.dispatch_claim(context, user, claim):
                result = _dispatch(context, user, {}, {}, payload['entitlement'], attempt_source=attempt_source,
                    command_data=payload['data'])
            return result
        finally:
            commands.finish(context, claim, result[1] if result and result[0] in {200, 201} else None)
    with press_lock(organization):
        config = _config(organization)
        entitlement = entitlement_state(organization, user, config=config)
        replay = _replay_or_refuse(context, entitlement)
        if replay is not None:
            return 200, replay
        if entitlement.get("limit") == "daily_cap":
            raise FirstArticleRefusal(409, DETAIL_DAILY_CAP, "daily_cap")
        prepared = _prepare(context, press, config)
        save_profile_edits(company, organization, press)
        brief = _approve(context, user, config, prepared)
        return _dispatch(context, user, prepared, brief, entitlement, attempt_source=attempt_source)


def switch_topic(context, user, data, *, idempotency_key=None):
    """Cancel a slow free first-article run as ``superseded`` and start attempt 2. Returns ``(status, body)``.

    Allowed only while the journey says ``switchTopicAvailable`` for that run.
    Everything that can refuse runs before the cancel: the journey's check
    (which includes the attempts, account and daily caps for attempt 2), the
    topic and the audience, and the brief. Only then is the run stopped at
    Content Factory, its attempt released (not consumed) and attempt 2
    started, so a refused switch leaves the running article untouched. A third
    attempt is never offered.
    """
    from content_factory.service_capabilities import require_writable
    require_writable()
    require_connected_website(context.organization)  # Check both gates before stopping the first article.
    if idempotency_key is not None and applies(context.organization):
        from .first_article_switch_commands import switch_topic_command
        return switch_topic_command(context, user, data, idempotency_key)
    from workflow_runs.models import ContentFactoryRun
    from .article_publication_evidence import cancellation_receipt, expected_article_cancellation, publication_state, run_binding
    from .first_article_switch_commands import check_replacement, safe_to_supersede
    from .first_article_entitlement import entitlement_state, release_entitlement
    from .founder_journey import project_founder_journey
    from .run_cancellation import cancellation_request_fields
    from . import vibe_marketing_views as views
    organization, company = context.organization, context.company
    require_owner(user, organization)
    data = data if isinstance(data, dict) else {}
    run_id = data.get("runId")
    if not isinstance(run_id, str) or not run_id.strip():
        raise FirstArticleRefusal(409, DETAIL_SWITCH_UNAVAILABLE, "not_available")
    press = parse_press({**{key: data.get(key) for key in ("topicId", "customTopic") if key in data},
                         "expectedCostPoints": 0})
    with press_lock(organization):
        journey = project_founder_journey(organization, user=user, company=company)
        if not journey.get("switchTopicAvailable") or journey.get("runId") != run_id:
            raise FirstArticleRefusal(409, DETAIL_SWITCH_UNAVAILABLE, "not_available")
        run = ContentFactoryRun.objects.filter(organization_id=organization.pk, run_id=run_id).first()
        if run is None or not is_first_article_request(run, company):
            raise FirstArticleRefusal(409, DETAIL_SWITCH_UNAVAILABLE, "not_available")
        config = _config(organization)
        prepared = _prepare(context, press, config, audience_override={**press, "audienceId": None,
                                                                         "audienceDescription": None})
        check_replacement(run, prepared["topic"]["title"])
        binding = run_binding(run)
        if not binding:
            raise FirstArticleRefusal(409, DETAIL_SWITCH_UNAVAILABLE, "not_available")
        brief = _approve(context, user, config, prepared)

        remote = views._call_content_factory_run_action(
            run_id=run.run_id, action="cancel", workflow=run.workflow,
            payload={**cancellation_request_fields("superseded", "system"),
                     "expected_cancellation_v1": expected_article_cancellation(run)})
        remote = remote if isinstance(remote, dict) else {}
        # A status alone cannot release an attempt. A draft may also have
        # arrived between the founder pressing Switch and the worker replying.
        with transaction.atomic():
            run = ContentFactoryRun.objects.select_for_update().filter(pk=run.pk, organization=organization).first()
            if run is None or run_binding(run) != binding or not safe_to_supersede(run):
                raise FirstArticleRefusal(409, DETAIL_SWITCH_UNAVAILABLE, "not_available")
            try:
                receipt = cancellation_receipt(run, remote)
                status = int(remote.get("content_factory_status_code") or 0)
            except (ValueError, TypeError, OverflowError):
                raise FirstArticleRefusal(409, DETAIL_SWITCH_UNAVAILABLE, "not_available")
            if (remote.get("error") or status >= 400 or not receipt or receipt.get("delivered_value") is not False
                    or receipt.get("outcome") != "no_article_effect"
                    or publication_state(run, result=remote) not in {"none", "setup_only"}):
                raise FirstArticleRefusal(409, DETAIL_SWITCH_UNAVAILABLE, "not_available")
            release_entitlement(organization=organization, run=run, reason="superseded")
            try:
                views._cancel_local_article_run(run=run, organization=organization, remote_data=remote,
                                                cancellation_reason="superseded", cancelled_by="system")
            except (ValueError, TypeError):
                raise FirstArticleRefusal(409, DETAIL_SWITCH_UNAVAILABLE, "not_available")
        entitlement = entitlement_state(organization, user, config=config)
        if not entitlement.get("free"):
            # Admitted a moment ago; another startup took the last daily slot in
            # between. The released attempt is offered again from the card.
            logger.warning("first_article_switch_lost_slot org=%s run=%s limit=%s", organization.pk, run.run_id,
                           entitlement.get("limit"))
            raise FirstArticleRefusal(409, DETAIL_SWITCH_UNAVAILABLE, "not_available")
        return _dispatch(context, user, prepared, brief, entitlement, attempt_source="switch_topic")
