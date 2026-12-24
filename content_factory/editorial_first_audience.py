"""One-sentence approved customer profile for a founder's first article.

Pressing "Write my first article" is the owner's approval of the audience the
founder typed (decision 1 of the founder journey overhaul, 29 Oct 2026). This
module is a thin wrapper over ``editorial_views.mutate_catalog_response``: it
appends one schema v2 audience and activates it in the same owner-locked save,
so the organisation/owner locks, the single catalogue version bump and the
owner approval receipt (``approved_by``/``approved_at``/``approval_history``)
all come from the existing audited path. The approval method is recorded in a
structured log line and in the response, never by rewriting approval_history.

A new audience is always "helpful information only" (``allow_no_offer``): it
cannot yet be in any offer's ``audience_ids``. Binding an approved call to
action to it stays with the catalogue editor.
"""
from __future__ import annotations

import logging
import re

from rest_framework.response import Response

from .editorial_catalog import OFFER_PAGE_CHECKS_KEY, article_brief_for_catalog, catalog_payload, review_payload
from .models import OrganizationContentConfig
from .offer_page_checks import offer_page_check_payload
from .startup_words import lower_first, people, readers

logger = logging.getLogger(__name__)

APPROVAL_METHOD = "first_article_press"
NO_OFFER_REASON = "No approved call to action yet."
ACCEPTANCE_CRITERIA = ("Answers the reader's question in plain English",)
DEFAULT_COUNTRY = "AU"
DESCRIPTION_MIN, DESCRIPTION_MAX = 3, 280
NAME_MAX = 80
NAME_WORDS = 6
#: From here on a sentence about people no longer says who they are.
_SAYS_MORE = frozenset("who whom whose that which where when while because if so but looking wanting trying needing seeking wishing hoping".split())
#: And none of these ends a name.
_LEADS_ON = frozenset("a an the to of in at on by for from with without and or their our your its".split())

# Free-text startup locations ("Melbourne, Australia", "Auckland NZ") mapped to
# ISO 3166 alpha-2 markets. Country, state and province names are matched
# first, then state abbreviations, then cities, because cities repeat across markets
# ("Perth, Scotland", "Victoria, BC, Canada"). Within a tier the longest term
# wins, so "New South Wales" is not read as "Wales". Ambiguous short words
# ("us", "act") count only as the whole location. Unknown text keeps the
# Australian default.
_REGION_TERMS = {
    "AU": ("australia", "new south wales", "queensland", "tasmania", "western australia", "south australia",
           "northern territory", "australian capital territory"),
    "NZ": ("new zealand", "aotearoa"),
    "GB": ("united kingdom", "england", "scotland", "wales", "northern ireland", "britain"),
    "US": ("united states", "usa", "california", "florida", "texas"),
    "CA": ("canada", "british columbia", "ontario", "quebec", "alberta", "nova scotia"),
    "SG": ("singapore",),
    "IN": ("india",),
    "IE": ("ireland",),
}
_ABBREVIATION_TERMS = {
    "AU": ("nsw", "vic", "qld", "tas"),
    "NZ": ("nz",),
    "GB": ("uk",),
    "CA": ("bc",),
}
_PLACE_TERMS = {
    "AU": ("victoria", "sydney", "melbourne", "brisbane", "perth", "adelaide", "hobart", "canberra", "darwin",
           "gold coast"),
    "NZ": ("auckland", "wellington", "christchurch"),
    "GB": ("london",),
    "US": ("new york", "san francisco"),
    "CA": ("toronto", "vancouver", "montreal"),
    "IN": ("bengaluru", "bangalore", "mumbai", "delhi"),
    "IE": ("dublin",),
}
_WEBSITE_ENDINGS = {"au": "AU", "nz": "NZ", "uk": "GB", "us": "US", "ca": "CA", "sg": "SG", "in": "IN", "ie": "IE"}
_WHOLE_LOCATION = {
    "au": "AU", "sa": "AU", "wa": "AU", "nt": "AU", "act": "AU", "nz": "NZ", "uk": "GB", "gb": "GB",
    "us": "US", "ca": "CA", "sg": "SG", "in": "IN", "ie": "IE",
}


def _longest_first(table):
    return sorted(((term, code) for code, terms in table.items() for term in terms),
                  key=lambda pair: len(pair[0]), reverse=True)


_LOCATION_TIERS = tuple(_longest_first(table) for table in (_REGION_TERMS, _ABBREVIATION_TERMS, _PLACE_TERMS))


def country_from_location(location, default=DEFAULT_COUNTRY) -> str:
    """Two upper-case letters for the startup's market, or the default when the words name no place we know."""
    words = re.sub(r"[^a-z]+", " ", str(location or "").casefold()).strip()
    if words in _WHOLE_LOCATION:
        return _WHOLE_LOCATION[words]
    text = f" {words} "
    for tier in _LOCATION_TIERS:
        for term, code in tier:
            if f" {term} " in text:
                return code
    return default


def market(location, domain) -> str:
    """Where a startup's readers are until its founder says otherwise: where the startup says it is, else the country in
    the ending of its website's address, else Australia."""
    ending = str(domain or "").casefold().rpartition(".")[2]
    return country_from_location(location, default=_WEBSITE_ENDINGS.get(ending, DEFAULT_COUNTRY))


def market_of(context) -> str:
    return market(getattr(getattr(context, "company", None), "location", ""),
                  getattr(getattr(context, "organization", None), "domain", ""))


def _reader_task(description: str) -> str:
    """Deterministic, non-empty reader task: 'Understand <description>'."""
    return f"Understand {lower_first(description.rstrip(' .'))}"


def _default_name(description: str) -> str:
    """Who they are, without what is said about them: a founder reads "Writing for Visitors to Sydney"."""
    words = readers(description).split()
    if len(words) > NAME_WORDS:
        words = words[:NAME_WORDS]
        ends = next((at for at, word in enumerate(words) if at and word.strip(",;:").casefold() in _SAYS_MORE), len(words))
        words = words[:ends]
        while len(words) > 1 and words[-1].strip(",;:").casefold() in _LEADS_ON:
            words.pop()
    return " ".join(words)[:NAME_MAX].strip(" ,;:.")


def _audience_id(name: str, taken: set[str]) -> str:
    base = re.sub(r"[^a-z0-9]+", "-", name.casefold()).strip("-")[:60].strip("-") or "customer"
    candidate, suffix = base, 2
    while candidate in taken:
        candidate, suffix = f"{base}-{suffix}", suffix + 1
    return candidate


def _parse(data):
    """Return (description, name, expected_version) or an error message."""
    description = data.get("description")
    if not isinstance(description, str) or not DESCRIPTION_MIN <= len(description.strip()) <= DESCRIPTION_MAX:
        return None, "Describe your typical customer in a short sentence."
    description = " ".join(people(description).split())
    if len(description) < DESCRIPTION_MIN:
        return None, "Describe your typical customer in a short sentence."
    name = data.get("name")
    if name is not None and (not isinstance(name, str) or len(name.strip()) > NAME_MAX):
        return None, "Use a customer profile name of up to 80 characters."
    name = " ".join(name.split()) if isinstance(name, str) and name.strip() else _default_name(description)
    version = data.get("expected_editorial_catalog_version")
    if type(version) is not int or version < 0:
        return None, "Reload your customer profiles and try again."
    return (description, name, version), None


def _strategy(organization):
    config = OrganizationContentConfig.objects.filter(organization=organization).first()
    strategy = config.pillar_strategy if config else {}
    return strategy if isinstance(strategy, dict) else {}


def _startup_name(context) -> str:
    return (str(getattr(context.company, "name", "") or "").strip()
            or str(getattr(context.organization, "name", "") or "").strip()
            or "this startup")


def _brief(strategy, audience, *, country, startup_name):
    """Build an article brief that passes article_brief_for_catalog, or None.

    A no-offer audience gets a 'helpful information only' brief. An audience
    that needs an offer uses the single approved offer covering it in this
    country; with zero or several such offers the owner must choose, so the
    client keeps its existing confirmation flow.
    """
    brief = {
        "audience_id": audience["id"], "audience_version": audience["version"],
        "conversion_intent": "none", "offer_id": None, "offer_version": None,
        "no_offer_reason": NO_OFFER_REASON, "country": country,
        "reader_task": audience["reader_task"],
        "distinct_contribution": f"Practical guidance from {startup_name}",
        "acceptance_criteria": list(ACCEPTANCE_CRITERIA),
    }
    if not audience.get("allow_no_offer"):
        offers = [offer for offer in catalog_payload(strategy)["cta_options"]
                  if offer["status"] == "approved" and audience["id"] in offer["audience_ids"]
                  and country in offer["countries"]]
        if len(offers) != 1:
            return None
        brief.update(conversion_intent="offer", offer_id=offers[0]["id"],
                     offer_version=offers[0]["version"], no_offer_reason=None)
    try:
        return article_brief_for_catalog(strategy, {"editorial_brief": brief})
    except ValueError as exc:
        logger.warning("editorial_first_audience_brief_rejected audience_id=%s error=%s", audience["id"], exc)
        return None


def _payload(strategy, audience, *, country, startup_name, catalog):
    return {
        "catalog": catalog,
        "audience_id": audience["id"],
        "audience_version": audience["version"],
        "approval_method": APPROVAL_METHOD,
        "editorial_brief": _brief(strategy, audience, country=country, startup_name=startup_name),
    }


def _existing_approved(current):
    approved = [item for item in current["audience_options"] if item["status"] == "approved"]
    # Prefer a profile that can already write without an offer.
    return next((item for item in approved if item.get("allow_no_offer")), approved[0] if approved else None)


def first_audience_response(context, owner_user_id, data, *, command_key=None, command_body=None) -> Response:
    """Save and approve the founder's one-sentence customer profile.

    ``context`` is the caller's ``FounderCompanyContext`` (already scoped to a
    company the user owns). Returns 201 for a newly approved audience, 200 when
    an approved audience already exists (including a replay), or the error
    response of ``mutate_catalog_response`` unchanged.
    """
    if command_key is not None:
        return _keyed_first_audience_response(context, owner_user_id, data,
            command_key=command_key, command_body=command_body)
    from .editorial_views import mutate_catalog_response

    if not isinstance(data, dict):
        return Response({"error": "Expected a JSON object"}, status=400)
    parsed, message = _parse(data)
    if message:
        return Response({"error": message}, status=400)
    description, name, expected_version = parsed
    organization = context.organization
    country = market_of(context)
    startup_name = _startup_name(context)
    strategy = _strategy(organization)
    try:
        current = review_payload(strategy)
    except ValueError:
        return Response({"error": "Stored catalog requires administrator repair"}, status=409)

    existing = _existing_approved(current)
    if existing is not None:
        catalog = {**current, OFFER_PAGE_CHECKS_KEY: offer_page_check_payload(strategy)}
        return Response(_payload(strategy, existing, country=country, startup_name=startup_name,
                                 catalog=catalog), status=200)

    audience_id = _audience_id(name, {item["id"] for item in current["audience_options"]})
    option = {
        "catalog_schema_version": 2, "id": audience_id, "name": name, "description": description,
        "reader_task": _reader_task(description), "allow_no_offer": True,
        "status": "draft", "version": 1, "approved_by": None, "approved_at": None,
    }
    response = mutate_catalog_response(
        {"pk": organization.pk},
        {
            "audience_options": [*current["audience_options"], option],
            "expected_editorial_catalog_version": expected_version,
            "activate_entries": [{"kind": "audience", "id": audience_id, "version": 1}],
        },
        owner_context=context, owner_user_id=owner_user_id,
    )
    if response.status_code != 200:
        return response
    audience = next((item for item in response.data["audience_options"] if item["id"] == audience_id), None)
    if audience is None or audience["status"] != "approved":
        logger.error("editorial_first_audience_not_approved org_id=%s audience_id=%s", organization.pk, audience_id)
        return Response({"error": "Your customer profile could not be saved. Please try again."}, status=409)
    actor = f"user:{owner_user_id}"
    logger.info(
        "editorial_first_audience_approved org_id=%s audience_id=%s actor=%s approval_method=%s",
        organization.pk, audience_id, actor, APPROVAL_METHOD,
        extra={"org_id": organization.pk, "audience_id": audience_id, "actor": actor,
               "approval_method": APPROVAL_METHOD},
    )
    return Response(_payload(_strategy(organization), audience, country=country, startup_name=startup_name,
                             catalog=response.data), status=201)


def _keyed_first_audience_response(context, owner_user_id, data, *, command_key=None, command_body=None) -> Response:
    """Retain keyed v2 first-audience approval without changing IF08/no-key semantics."""
    if command_key is None:
        return first_audience_response(context, owner_user_id, data)
    from django.db import transaction
    from organizations.models import Organization
    from founder_tools.models import VibeRaisingCompany, VibeRaisingProfile
    from .catalog_commands import KEY, CatalogCommandConflict, prepare_command, record_command
    from .editorial_catalog import content_hash
    from .editorial_views import _lock_catalog_actor
    from .p2_foundation import p2_applies
    original_body = data if command_body is None else command_body
    stored = OrganizationContentConfig.objects.filter(organization=context.organization).first()
    initial = stored.pillar_strategy if stored else {}
    if not isinstance(initial, dict):
        return Response({"error": "Stored catalogue requests cannot be verified."}, status=409)
    if not p2_applies(context.organization) and KEY not in initial:
        return first_audience_response(context, owner_user_id, data)
    try:
        with transaction.atomic():
            organization = Organization.objects.select_for_update().get(pk=context.organization.pk)
            company = _lock_catalog_actor(context, owner_user_id, organization)
            config = OrganizationContentConfig.objects.select_for_update().filter(organization=organization).first()
            strategy = config.pillar_strategy if config else {}
            command = prepare_command(strategy=strategy, organization=organization, company=company,
                user_id=owner_user_id, key=command_key, body=original_body, action="first_audience")
            if command is None:
                return first_audience_response(context, owner_user_id, data)
            current = review_payload(strategy)
            if command.replay:
                selected = command.previous["selection"]
                audience = next((item for item in current["audience_options"]
                    if item["id"] == selected["id"] and item["version"] == selected["version"]
                    and item["status"] == "approved" and content_hash(item) == selected["content_sha256"]), None)
                if audience is None:
                    raise CatalogCommandConflict("The audience from this request changed. Review the current catalogue.")
                catalog = {**current, OFFER_PAGE_CHECKS_KEY: offer_page_check_payload(strategy)}
                return Response(_payload(strategy, audience,
                    country=market_of(context),
                    startup_name=_startup_name(context), catalog=catalog),
                    headers={"Idempotent-Replayed": "true",
                        "X-Catalog-Command-Revision": str(command.previous["catalog_version"])})
            parsed, message = _parse(data)
            if message:
                return Response({"error": message}, status=400)
            description, name, version = parsed
            if version != current["editorial_catalog_version"]:
                raise CatalogCommandConflict("The catalogue changed. Review the current audience before continuing.")
            existing = _existing_approved(current)
            if existing is not None and (existing.get("description") != description or existing.get("name") != name):
                raise CatalogCommandConflict("Another audience is already approved. Review it before continuing.")
            response = first_audience_response(context, owner_user_id, data)
            if response.status_code not in {200, 201}:
                transaction.set_rollback(True)
                # No remote work exists here; refuse without committing a partial command.
                if response.status_code >= 500:
                    raise CatalogCommandConflict("The audience request could not be confirmed.")
                return response
            config = OrganizationContentConfig.objects.select_for_update().get(organization=organization)
            updated = config.pillar_strategy
            audience = next((item for item in review_payload(updated)["audience_options"]
                if item["id"] == response.data["audience_id"] and item["version"] == response.data["audience_version"]
                and item["status"] == "approved"), None)
            if audience is None:
                raise CatalogCommandConflict("The accepted audience cannot be verified.")
            config.pillar_strategy = record_command(original=strategy, updated=updated, body=original_body,
                command=command, response=review_payload(updated), selection={"id": audience["id"],
                    "version": audience["version"], "content_sha256": content_hash(audience)})
            config.save(update_fields=["pillar_strategy", "updated_at"])
            return response
    except (PermissionError, VibeRaisingProfile.DoesNotExist):
        return Response({"error": "Only the current active startup owner can change this catalogue."}, status=403)
    except (Organization.DoesNotExist, VibeRaisingCompany.DoesNotExist):
        return Response({"error": "Company configuration not found"}, status=404)
    except CatalogCommandConflict as exc:
        return Response({"error": str(exc), "code": "editorial_catalog_conflict"}, status=409)
    except ValueError as exc:
        return Response({"error": str(exc), "code": "invalid_editorial_catalog"}, status=400)
