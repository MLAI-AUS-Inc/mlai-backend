"""Community directory reads, independent of private-message import consent."""

import hashlib
import json
import re
import uuid
from contextlib import contextmanager
from types import SimpleNamespace

from django.core.cache import cache
from slack_sdk.errors import SlackApiError

from community_chat.onboarding import require_community_access
from integrations.models import (
    CommunityBridgeChannel,
    CommunityBridgePlatform,
    SlackDmMirrorConversation,
)
from integrations.services import slack_dm_mirror as mirror
from integrations.services import slack_directory_authority as directory
from integrations.services.slack_mentions import _members, _search_directory, search_mentions
from integrations.services.slack_roo import public_roo_points_alias, public_roo_target
from integrations.services.slack_workspace_users import cache_key, cached_workspace_snapshot
from agent_runtime.mention_directory import taggable_agents
from roo.points_request_workflow import ROO_POINTS_CHANNEL_ID


# The live "is this Slack channel still public and joined" proof is reused for
# this long. A channel made private in Slack can show old member flags for at
# most this window; the bridge row's own visibility is checked on every read.
PUBLIC_PROOF_SECONDS = 60
# The assembled people list is shared by every member for one snapshot version.
DIRECTORY_PAYLOAD_SECONDS = 300
DIRECTORY_RETRY_SECONDS = 30
MEMBERSHIP_LOOKUP_LIMIT = 50
_SLACK_ID = re.compile(r"[UW][A-Z0-9]+")


def _valid_channel_id(channel_id):
    try:
        uuid.UUID(str(channel_id))
    except (ValueError, TypeError, AttributeError) as exc:
        raise mirror.SlackDmMirrorError("Choose a valid MLAI Chat channel.") from exc


def _live_private_mirror(user, channel_id):
    private = (
        SlackDmMirrorConversation.objects.select_related("grant__connection")
        .filter(
            grant__user=user,
            mlai_channel_id=channel_id,
        )
        .first()
    )
    live = bool(
        private
        and private.status == "live"
        and private.grant.status == "active"
        and private.grant.revoked_at is None
    )
    return private, live


def _bridge_row_still_public(public):
    """The bridge records Slack visibility changes; never reuse proof past them."""
    return (
        getattr(public, "slack_visibility", "public") == "public"
        and getattr(public, "slack_archived", False) is not True
    )


@contextmanager
def _public_channel_reader(user, channel_id, private):
    """Yield a directory reader for this channel, with current public proof.

    The proof (Slack ``conversations_info``) is reused for
    ``PUBLIC_PROOF_SECONDS`` per read authority and source channel, so typing
    a name no longer costs a live Slack call on every request.
    """
    workspace = directory.configured_workspace()
    public = CommunityBridgeChannel.objects.filter(
        enabled=True, destination_platform=CommunityBridgePlatform.BUZZ,
        destination_channel_id=channel_id, slack_workspace_id=workspace,
    ).first()
    member_room = public is not None and public.audience == "members"
    authority = directory.capture_reader(
        workspace, channel_id=public.slack_channel_id if public else "",
        user_id=user.pk if member_room else None, refresh_token=True,
    )
    state = SimpleNamespace(
        workspace=workspace, public=public, member_room=member_room,
        membership_unknown=bool(private),
        source=public.slack_channel_id if public else "",
    )
    if authority is None and not member_room:
        # Community names remain available without claiming channel membership
        # when no current joined reader can prove that particular channel.
        authority = directory.capture_reader(workspace, refresh_token=True)
        state.membership_unknown = bool(private or public)
        state.source = ""
    if authority is None:
        raise mirror.SlackDmMirrorAuthorizationError("A current Slack directory reader is required.")
    scope = directory.cache_scope(authority)
    state.authority = authority

    def scoped_key(category, value):
        return cache_key(scope, category, value)

    state.scoped_key = scoped_key
    source = state.source
    with directory.fence(authority, channel_id=source,
                         room_id=channel_id if source else "", requester_id=user.pk) as (_, connection):
        def read(method, **kwargs):
            try:
                return directory.read(authority, connection, method, **kwargs)
            except SlackApiError as exc:
                if method == "conversations_members" and exc.response.get("error") in {
                    "channel_not_found", "not_in_channel", "missing_scope",
                }:
                    state.membership_unknown = True
                    return {"members": [], "response_metadata": {"next_cursor": ""}}
                raise

        state.read = read
        # Cached membership still needs current public-source proof. Otherwise
        # a private/Connect transition could disclose the prior member list.
        if source:
            proof_key = scoped_key("public-proof", source)
            proof = cache.get(proof_key) if _bridge_row_still_public(public) else None
            if proof == "unknown":
                state.membership_unknown = True
            elif proof != "joined":
                proof = "joined"
                try:
                    info = mirror._invoke_slack_with_locked_connection(
                        authority, connection, "conversations_info", channel=source)
                    raw = info.get("channel") or {}
                    if (info.get("ok") is not True or not directory.access._public_channel_response(info, source)
                            or raw.get("is_archived") is True or raw.get("is_member") is not True):
                        cache.delete(proof_key)
                        raise mirror.SlackDmMirrorAuthorizationError("Current public channel access is required.")
                except SlackApiError as exc:
                    if exc.response.get("error") not in {"channel_not_found", "not_in_channel", "missing_scope"}:
                        raise
                    state.membership_unknown = True
                    proof = "unknown"
                cache.set(proof_key, proof, timeout=PUBLIC_PROOF_SECONDS)
        yield state


def search_workspace_mentions(user, *, channel_id, query="", cursor="", limit=50):
    """Expose names and avatars to members, without granting private Slack reads.

    Private channel membership still uses the owner's current import authority.
    Paused imports can search the community directory but reveal no membership.
    Invitations and DM creation retain their separate owner-consent checks.
    """
    require_community_access(user)
    _valid_channel_id(channel_id)
    private, live = _live_private_mirror(user, channel_id)
    if live:
        return search_mentions(
            private.grant,
            channel_id=channel_id,
            query=query,
            cursor=cursor,
            limit=limit,
        )

    with _public_channel_reader(user, channel_id, private) as state:
        workspace, public, source = state.workspace, state.public, state.source
        authority = state.authority
        result = _search_directory(
            workspace=workspace, channel="" if state.membership_unknown else source, private=None,
            query=query, cursor=cursor, limit=limit, read=state.read,
            cache_key=state.scoped_key, validate=lambda: None,
            membership_unknown=state.membership_unknown,
            snapshot_reader=lambda version: cached_workspace_snapshot(workspace, version=version, authority=authority),
        )
        if state.membership_unknown:
            if public:
                cache.delete(state.scoped_key("members", public.slack_channel_id))
            for entry in result["users"]:
                entry["is_member"] = None
                entry["native_only"] = False
        if public and not state.member_room and str(channel_id) != str(ROO_POINTS_CHANNEL_ID):
            alias = public_roo_points_alias(workspace)
            target = public_roo_target()
            if alias and target:
                for entry in result["users"]:
                    if entry["slack_user_id"] == target[1]:
                        entry["is_bot"] = True
                        entry["mention_alias_pubkey"] = alias
        return result


def workspace_mention_membership(user, *, channel_id, slack_user_ids=None):
    """Report Slack channel membership without a directory search.

    Clients keep the community people list locally. With ``slack_user_ids``
    they ask about up to 50 people; without it they get the channel's whole
    member id list (``member_ids``), the same facts a search already reveals
    one person at a time. ``None`` means membership cannot be proven now.
    """
    require_community_access(user)
    _valid_channel_id(channel_id)
    if slack_user_ids is not None and (
        not isinstance(slack_user_ids, list)
        or not 1 <= len(slack_user_ids) <= MEMBERSHIP_LOOKUP_LIMIT
        or any(not isinstance(value, str) or not _SLACK_ID.fullmatch(value) for value in slack_user_ids)
    ):
        raise mirror.SlackDmMirrorError(
            f"Choose one to {MEMBERSHIP_LOOKUP_LIMIT} Slack people."
        )
    ids = list(dict.fromkeys(slack_user_ids or []))

    def answer(members, *, native_only, pending, aliases=None):
        known = members is not None
        payload = {
            "members": {slack_id: (slack_id in members) if known else None for slack_id in ids},
            "native_only": native_only,
            "membership_pending": pending,
            # Same rule as the search: public rooms route Roo to its worker key.
            "mention_aliases": aliases or {},
        }
        if slack_user_ids is None:
            payload["member_ids"] = sorted(members) if known else None
        return payload

    private, live = _live_private_mirror(user, channel_id)
    if live:
        return answer(set(private.participant_slack_ids or []), native_only=False, pending=False)
    with _public_channel_reader(user, channel_id, private) as state:
        members = None
        if state.source and not state.membership_unknown:
            members = _members(state.read, state.scoped_key, state.source)
        elif not state.membership_unknown:
            # A channel not connected to Slack has no Slack members, as in search.
            members = set()
        if state.membership_unknown:
            if state.public:
                cache.delete(state.scoped_key("members", state.public.slack_channel_id))
            members = None
        aliases = {}
        if state.public and not state.member_room and str(channel_id) != str(ROO_POINTS_CHANNEL_ID):
            alias = public_roo_points_alias(state.workspace)
            target = public_roo_target()
            if alias and target:
                aliases[target[1]] = alias
        return answer(
            members,
            native_only=not state.source and not state.membership_unknown,
            pending=bool(state.source) and not state.membership_unknown and members is None,
            aliases=aliases,
        )


def _directory_version(users):
    material = json.dumps(users, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(material.encode()).hexdigest()[:32]


def _directory_payload(workspace, snapshot):
    key = cache_key(workspace, "mention-directory-v2", snapshot["version"])
    payload = cache.get(key)
    if isinstance(payload, dict) and isinstance(payload.get("users"), list):
        return payload
    from integrations.models import CommunityBridgeIdentityLink
    from integrations.services.community_bridge.identity import verified_identity_for_slack

    users = [
        {field: value for field, value in person.items() if field != "search"}
        for person in snapshot["users"]
        if isinstance(person, dict) and person.get("slack_user_id")
    ]
    linked = set(
        CommunityBridgeIdentityLink.objects.filter(
            slack_workspace_id=workspace,
            revoked_at__isnull=True,
        ).values_list("slack_user_id", flat=True)
    )
    for person in users:
        if person["slack_user_id"] not in linked:
            continue
        identity = verified_identity_for_slack(
            slack_workspace_id=workspace, slack_user_id=person["slack_user_id"],
        ) or {}
        if identity.get("buzz_pubkey"):
            person["pubkey"] = identity["buzz_pubkey"]
        if identity.get("user_profile_id"):
            person["profile_id"] = identity["user_profile_id"]
    # Roo is offered even before the workspace snapshot lists it.
    target = public_roo_target()
    if target and target[0] == workspace and not any(person["slack_user_id"] == target[1] for person in users):
        users.append({"slack_user_id": target[1], "display_name": "Roo", "avatar_url": "", "is_bot": True})
    for person in users:
        # Slack apps are agents too; the app marks every agent row the same way.
        if person.get("is_bot"):
            person.update(kind="agent", agent_kind="slack_bot")
        else:
            person["kind"] = "human"
    users.sort(key=lambda person: (str(person.get("display_name") or "").casefold(), person["slack_user_id"]))
    payload = {"workspace_id": workspace, "version": _directory_version(users), "users": users}
    cache.set(key, payload, timeout=DIRECTORY_PAYLOAD_SECONDS)
    return payload


def workspace_mention_directory(user, *, version=""):
    """The whole community people list (names, photos, ids) for local search.

    Built from the cached workspace snapshot only: no Slack call. Channel
    membership is not included; see ``workspace_mention_membership``. With
    ``AGENT_RUNTIME_MENTION_DIRECTORY_AGENTS`` on, ``agents`` lists MLAI Chat
    agents (personal Dots, community agents) that members can tag.
    """
    require_community_access(user)
    workspace = directory.configured_workspace()
    authority = directory.capture_reader(workspace, refresh_token=True)
    if authority is None:
        raise mirror.SlackDmMirrorAuthorizationError("A current Slack directory reader is required.")
    snapshot = cached_workspace_snapshot(workspace, authority=authority)
    agents = taggable_agents()
    if snapshot is None:
        return {"workspace_id": workspace, "version": "", "users": [], **({"agents": agents} if agents else {}),
                "retry_after_seconds": DIRECTORY_RETRY_SECONDS}
    payload = _directory_payload(workspace, snapshot)
    if agents:
        # Agents come from MLAI Chat, not Slack, so they change on their own clock.
        payload = {**payload, "agents": agents,
                   "version": _directory_version({"users": payload["users"], "agents": agents})}
    if version and version == payload["version"]:
        return {"workspace_id": workspace, "version": payload["version"], "unchanged": True}
    return payload
