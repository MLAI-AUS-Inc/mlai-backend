"""Explicit company-only discovery and import for Studio Sales."""
from hashlib import sha256
import json
import re
from unicodedata import category

import requests
from django.conf import settings
from django.core import signing
from django.db import connection, transaction
from django.db.models import Q

from . import services
from .models import AccountKind, AccountLifecycle, StudioAccount

SEARCH_URL = "https://api.crustdata.com/company/search"
LIMIT = 15
MAX_RESPONSE_BYTES = 256 * 1024
SELECTION_SALT = "crm.studio.crustdata.company.v1"
SELECTION_SECONDS = 15 * 60
DOMAIN = re.compile(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?(?:\.[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?)+")


def configured():
    return bool(getattr(settings, "STUDIO_SALES_CRUSTDATA_ENABLED", False)
                and getattr(settings, "STUDIO_SALES_CRUSTDATA_API_KEY", ""))


def _text(value, length):
    if not isinstance(value, str):
        return ""
    clean = "".join(" " if category(char) in {"Cc", "Cs"} else char for char in value)
    return " ".join(clean.split())[:length]


def _domain(value):
    if not isinstance(value, str):
        return ""
    value = value.strip().lower().rstrip(".").removeprefix("www.")
    return value if len(value) <= 249 and DOMAIN.fullmatch(value) else ""


def _companies(payload):
    if not isinstance(payload, dict) or not isinstance(payload.get("companies"), list):
        raise services.SalesError("prospecting_unavailable", 502)
    seen = set()
    for item in payload["companies"][:LIMIT]:
        basic = item.get("basic_info") if isinstance(item, dict) else None
        if not isinstance(basic, dict):
            continue
        name, domain = _text(basic.get("name"), 300), _domain(basic.get("primary_domain"))
        if not name or not domain or domain in seen:
            continue
        seen.add(domain)
        taxonomy = item.get("taxonomy")
        industry = _text(taxonomy.get("professional_network_industry"), 180) if isinstance(taxonomy, dict) else ""
        yield {"name": name, "domain": domain, "industry": industry}


def search(actor, query):
    services.require_shared_access(actor)
    if not configured():
        raise services.SalesError("prospecting_disabled", 404)
    try:
        with requests.post(
            SEARCH_URL,
            headers={
                "Authorization": f"Bearer {settings.STUDIO_SALES_CRUSTDATA_API_KEY}",
                "x-api-version": "2025-11-01",
                "Accept": "application/json",
            },
            json={
                "search": {"query": query, "mode": "hybrid"},
                "fields": ["basic_info.name", "basic_info.primary_domain", "taxonomy.professional_network_industry"],
                "limit": LIMIT,
            },
            timeout=(3, 8),
            allow_redirects=False,
            stream=True,
        ) as response:
            if response.status_code == 429:
                raise services.SalesError("prospecting_rate_limited", 429)
            if response.status_code != 200:
                raise services.SalesError("prospecting_unavailable", 502)
            body = bytearray()
            for chunk in response.iter_content(chunk_size=16384):
                body.extend(chunk)
                if len(body) > MAX_RESPONSE_BYTES:
                    raise services.SalesError("prospecting_unavailable", 502)
            payload = json.loads(body)
    except (requests.RequestException, ValueError):
        raise services.SalesError("prospecting_unavailable", 502) from None
    return [
        {**company, "selection": signing.dumps(
            {"actor": str(actor.pk), "name": company["name"], "domain": company["domain"]},
            salt=SELECTION_SALT,
        )}
        for company in _companies(payload)
    ]


@transaction.atomic
def import_selection(actor, token):
    services.require_shared_access(actor)
    if not configured():
        raise services.SalesError("prospecting_disabled", 404)
    try:
        selection = signing.loads(token, salt=SELECTION_SALT, max_age=SELECTION_SECONDS)
    except signing.BadSignature:
        raise services.SalesError("prospecting_selection_expired", 400) from None
    if not isinstance(selection, dict) or selection.get("actor") != str(actor.pk):
        raise services.SalesError("prospecting_selection_expired", 400)
    name = _text(selection.get("name"), 300)
    domain = _domain(selection.get("domain"))
    if not name or not domain:
        raise services.SalesError("prospecting_selection_expired", 400)

    # Serialise provider imports for the same domain across administrators.
    # Manual account creation retains its existing semantics.
    lock = int.from_bytes(sha256(f"studio-prospect:{domain}".encode()).digest()[:8], "big", signed=True)
    with connection.cursor() as cursor:
        cursor.execute("SELECT pg_advisory_xact_lock(%s)", [lock])
    matches = list(StudioAccount.objects.filter(Q(domain__iexact=domain) | Q(domain__iexact=f"www.{domain}"))[:2])
    if len(matches) > 1:
        raise services.SalesError("prospecting_ambiguous_account", 409)
    if matches:
        return matches[0], False
    return services.write_account(actor, {
        "name": name, "domain": domain, "kind": AccountKind.BUSINESS, "lifecycle": AccountLifecycle.PROSPECT,
    }), True
