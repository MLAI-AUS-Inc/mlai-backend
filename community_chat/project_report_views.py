"""Signed private Studio hours for one current project. No report is published."""
import base64
import hashlib
import logging
import time
from types import SimpleNamespace

import requests
from coincurve import PublicKeyXOnly
from django.conf import settings
from rest_framework.parsers import JSONParser
from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response
from rest_framework.views import APIView

from integrations.services.chat_projects.binding import (
    ReviewRequired, decoded, encoded, hex_id, require, uuid,
)
from integrations.services.chat_projects.hours import day, load_work, project_hours, source_binding
from integrations.services.chat_projects.relay import digest, tag, verify
from roo.permissions import mlai_admin_role

from .authentication import CommunityChatAccountAuthentication
from .permissions import has_verified_installation
from .throttles import CommunityChatScopedThrottle

logger = logging.getLogger(__name__)
QUERY_URL = "https://chat.mlai.au/query"


def query_bytes(team, project, relay):
    """The device authorizes just these discovery and single-project filters."""
    return encoded([
        {"kinds": [39000, 39002], "#d": [team], "authors": [relay], "limit": 3},
        {"kinds": [39101], "#h": [team], "#d": [project], "authors": [relay], "limit": 2},
    ])


def _fetch(proof, body):
    # No caller-controlled URL, delegated credential, redirects, environment
    # proxies, retries or account cookies. The relay enforces NIP-98 replay.
    headers = {
        "Authorization": "Nostr " + base64.b64encode(encoded(proof)).decode("ascii"),
        "Content-Type": "application/json",
    }
    with requests.Session() as session:
        session.trust_env = False
        with session.post(QUERY_URL, data=body, headers=headers, allow_redirects=False,
                          stream=True, timeout=(2, 5)) as response:
            require(response.status_code == 200)
            result = bytearray()
            for chunk in response.iter_content(65536):
                require(len(result) + len(chunk) <= 2 * 1024 * 1024)
                result.extend(chunk)
    return decoded(result)


def _signed(event, author):
    require(event["pubkey"] == author and type(event["created_at"]) is int
            and isinstance(event["content"], str) and isinstance(event["tags"], list)
            and all(isinstance(t, list) and t and all(isinstance(v, str) for v in t) for t in event["tags"]))
    raw = digest(event)
    require(raw.hex() == event["id"]
            and PublicKeyXOnly(bytes.fromhex(author)).verify(bytes.fromhex(event["sig"]), raw))


def authorize(proof, key, team, project, relay, version, *, admin, reader):
    """Re-read signed current roles from the relay, never an ACL supplied by the caller."""
    body = query_bytes(team, project, relay)
    require(isinstance(proof, dict) and len(encoded(proof)) < 2048
            and set(proof) == {"kind", "created_at", "content", "pubkey", "tags", "sig", "id"}
            and proof["kind"] == 27235 and proof["content"] == "")
    _signed(proof, key)
    require(abs(time.time() - proof["created_at"]) <= 60 and len(proof["tags"]) == 4
            and tag(proof, "u") == QUERY_URL and tag(proof, "method") == "POST"
            and tag(proof, "payload") == hashlib.sha256(body).hexdigest()
            and uuid(tag(proof, "nonce")))
    events = _fetch(proof, body)
    require(isinstance(events, list) and len(events) == 3)
    states = {event["kind"]: event for event in events}
    require(set(states) == {39000, 39002, 39101})
    for kind in (39000, 39002):
        _signed(states[kind], relay)
        require(tag(states[kind], "d") == team)
    metadata = states[39000]
    require(tag(metadata, "t") == "tracker" and ["private"] in metadata["tags"]
            and not any(t[0] in {"public", "archived", "ttl", "ttl_deadline"} for t in metadata["tags"]))
    membership = [t for t in states[39002]["tags"] if t[:2] == ["p", key]]
    require(len(membership) == 1 and len(membership[0]) == 4)
    role = membership[0][3]
    require(role in {"owner", "admin", "member", "guest"})
    event = states[39101]
    verify(event, SimpleNamespace(channel_id=team, relay=relay), {39101})
    row = decoded(event["content"])
    require(row["id"] == tag(event, "d") == project and row["archived_at"] is None
            and row.get("deleted_at") is None and type(row["version"]) is int
            and row["version"] == version and tag(event, "v") == str(version))
    if admin and role in {"owner", "admin"}:
        return
    access = row.get("access")
    require(reader and isinstance(access, dict) and row["lead"] == access["lead"]
            and isinstance(access["clients"], list) and access["clients"]
            and isinstance(access["builders"], list))
    # Only the current relay-signed roster may join a retired signing key to a
    # verified installation. A human-readable name is never identity evidence.
    people = {}
    for entry in states[39002]["tags"]:
        if entry[:1] == ["tracker-person"]:
            require(len(entry) == 3)
            device, person = hex_id(entry[1]), uuid(entry[2])
            require(device not in people)
            people[device] = person

    def account(device):
        device = hex_id(device)
        return people.get(device, device)

    lead = account(access["lead"])
    clients = [account(k) for k in access["clients"]]
    workers = [lead, *(account(k) for k in access["builders"])]
    require(len(clients) == len(set(clients)) and len(workers) == len(set(workers))
            and len(set(clients + workers)) <= 500)
    viewer = account(key)
    require(viewer in clients or (viewer == lead and role != "guest"))


class ProjectReportView(APIView):
    """Render a private report for one account, device, team, project, and date interval."""

    authentication_classes = (CommunityChatAccountAuthentication,)
    permission_classes = (IsAuthenticated,)
    parser_classes = (JSONParser,)
    throttle_classes = (CommunityChatScopedThrottle,)
    community_chat_throttle_scope = "community_chat_home"

    def finalize_response(self, request, response, *args, **kwargs):
        response = super().finalize_response(request, response, *args, **kwargs)
        response["Cache-Control"] = "no-store, private"
        return response

    def post(self, request):
        payload = request.data
        try:
            require(isinstance(payload, dict)
                    and set(payload) in ({"team", "project", "version", "type", "proof"},
                                         {"team", "project", "version", "type", "proof", "start", "end"}))
            team, project = uuid(payload["team"]), uuid(payload["project"])
            version = payload["version"]
            require(type(version) is int and version > 0 and payload["type"] in {"hours", "breakdown", "availability"})
            start, end = (day(payload["start"]), day(payload["end"])) if "start" in payload else (None, None)
            require(not start or (payload["type"] != "availability" and start <= end))
        except (TypeError, ValueError, ReviewRequired):
            return Response({"error": "invalid_project_report"}, status=400)

        try:
            key = hex_id(request.community_chat_public_key)
            user = request.user
            installation = request.community_chat_installation_id
            require(user.is_active and has_verified_installation(user, key, installation)
                    and settings.STUDIO_REPORT_SOURCE_ENABLED
                    and settings.COMMUNITY_CHAT_RELAY_URL.rstrip("/") == "wss://chat.mlai.au")
            owner, source, original, relay, readers = source_binding(
                settings.STUDIO_REPORT_SOURCE_CONFIG, team, project
            )
            is_admin = mlai_admin_role(user) in {"admin", "superuser"}
            reader = str(user.community_chat_profile_id) in readers
            require(is_admin or reader)
            authorize(payload["proof"], key, team, project, relay, version, admin=is_admin, reader=reader)
        except (AttributeError, KeyError, IndexError, OSError, TypeError, ValueError, ReviewRequired,
                requests.RequestException, RecursionError, OverflowError):
            # The same response for inaccessible teams, unknown mappings, invalid
            # signatures, unavailable sources and revoked account grants.
            return Response({"error": "project_report_unavailable"}, status=403)

        if payload["type"] == "availability":
            # A scoped button hint only. Every report repeats proof and authorization.
            return Response({"team": team, "project": project, "version": version, "available": True})
        try:
            report = project_hours(load_work(source), source, owner, original,
                                   start=start, end=end, breakdown=payload["type"] == "breakdown")
        except (AttributeError, KeyError, IndexError, OSError, TypeError, ValueError, ReviewRequired,
                RecursionError, OverflowError):
            return Response({"error": "work_requires_review"}, status=503)
        if not has_verified_installation(user, key, installation):
            return Response({"error": "project_report_unavailable"}, status=403)
        logger.info("Private project report actor=%s project=%s type=%s status=%s",
                    user.pk, project, payload["type"], report["status"])
        return Response({"team": team, "project": project, "version": version, "type": payload["type"], **report})
