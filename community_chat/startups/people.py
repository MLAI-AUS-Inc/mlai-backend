"""Who wrote a shared Pulse update, and who else is on that startup's team.

Readers in MLAI Chat see a "Written by" pill and a "The team" card on each
update. The writer is whoever approved the version being shown; older
publications have no approval row, so they fall back to the startup's founder
(its first member). The team is the startup's current, active members.

Only names, avatars, the chat profile id and public chat key leave the server: never an email,
a role or a membership date. The block is added to signed-in MLAI Chat reads
only, not to the public link page or guest (emailed) pages.
"""
from django.contrib.auth import get_user_model
from django.db.models import F

from community_chat.models import CommunityChatDevice, DeviceBindingStatus

from founder_tools.models import StartupMembership, VibeRaisingCompany
from startup_updates.models import MonthlyUpdateApproval

MEMBER_FALLBACK = "MLAI member"
TEAM_LIMIT = 12


def _pubkeys(user_ids):
    """Each person's most recently used chat key, so the apps can open their profile."""
    keys = {}
    for user_id, key in CommunityChatDevice.objects.filter(
        user_id__in=user_ids, status=DeviceBindingStatus.VERIFIED, revoked_at__isnull=True,
    ).order_by(F("last_seen_at").desc(nulls_last=True), F("verified_at").desc(nulls_last=True),
               "-created_at").values_list("user_id", "public_key"):
        keys.setdefault(user_id, key)
    return keys


def _person(row, *, owner_id, pubkey=None):
    avatar = str(row["avatar_url"] or "")
    return {
        "name": f"{row['first_name']} {row['last_name']}".strip() or MEMBER_FALLBACK,
        "avatarUrl": avatar if avatar.startswith("https://") else None,
        "profileId": str(row["community_chat_profile_id"]),
        "pubkey": pubkey,
        "founder": row["pk"] == owner_id,
    }


def _legacy_owner(organization):
    from founder_tools.services import organization_owner_user_id
    try:
        return organization_owner_user_id(organization)
    except Exception:  # A reader's feed never fails because one startup's ownership is under review.
        return None


def attach_people(rows, values, *, published=True):
    """Add ``writtenBy`` and ``team`` to each payload, in a fixed number of queries.

    ``rows`` are MonthlyUpdateDraft rows and ``values`` their payloads, in the
    same order. ``published`` picks which revision's approver wrote it.
    """
    rows = list(rows)
    if not rows:
        return values
    revision_ids = [row.published_revision_id if published else row.current_revision_id for row in rows]
    writers = dict(MonthlyUpdateApproval.objects.filter(
        revision_id__in=[pk for pk in revision_ids if pk]).values_list("revision_id", "actor_id"))
    organization_ids = {row.organization_id for row in rows}
    companies = dict(VibeRaisingCompany.objects.filter(
        organization_id__in=organization_ids, membership_policy=VibeRaisingCompany.SHARED_ACCESS,
        closed_at__isnull=True,
    ).values_list("organization_id", "pk"))
    members = {}
    for company_id, user_id in StartupMembership.objects.filter(
        company_id__in=companies.values(), removed_at__isnull=True, user__is_active=True,
    ).order_by("joined_at", "id").values_list("company_id", "user_id"):
        members.setdefault(company_id, []).append(user_id)
    team_ids = {organization_id: members.get(companies.get(organization_id), []) for organization_id in organization_ids}
    owners = {}
    for row in rows:
        if row.organization_id in owners:
            continue
        ids = team_ids[row.organization_id]
        # The first member is the founder, as organization_owner_user_id reads it.
        owners[row.organization_id] = ids[0] if ids else (
            None if row.organization_id in companies else _legacy_owner(row.organization))
    wanted = {pk for pk in writers.values() if pk} | {pk for pk in owners.values() if pk}
    for ids in team_ids.values():
        wanted.update(ids[:TEAM_LIMIT + 1])
    people = {row["pk"]: row for row in get_user_model().objects.filter(pk__in=wanted, is_active=True).values(
        "pk", "first_name", "last_name", "avatar_url", "community_chat_profile_id")}
    keys = _pubkeys(list(people)) if people else {}
    for row, value, revision_id in zip(rows, values, revision_ids):
        owner_id = owners.get(row.organization_id)
        writer_id = writers.get(revision_id) if writers.get(revision_id) in people else None
        writer_id = writer_id or (owner_id if owner_id in people else None)
        value["writtenBy"] = _person(people[writer_id], owner_id=owner_id, pubkey=keys.get(writer_id)) if writer_id else None
        value["team"] = [_person(people[pk], owner_id=owner_id, pubkey=keys.get(pk)) for pk in team_ids[row.organization_id]
            if pk != writer_id and pk in people][:TEAM_LIMIT]
    return values
